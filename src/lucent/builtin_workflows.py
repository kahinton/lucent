"""Per-user built-in workflows: the single canonical definition and its seeder.

Every human user owns exactly one copy of the built-in workflow set. A copy is
a ``schedules`` row (there is no separate ``workflows`` table) with:

* ``organization_id`` — the user's organization (tenant boundary),
* ``user_id``         — the owner (migration 177). Every workflow row belongs
  to exactly one user; there is no org-global or NULL-owner built-in.
* ``created_by``      — also the user, so attribution and the migration-123
  trigger produce the matching ``auth_clearances`` owner grant automatically.
* ``builtin_key``     — the durable built-in identity (added by migration 177).
* ``is_system`` = true — still a built-in (protected from ad-hoc deletion).

Schema contract
---------------
This module requires, from migration 177:

* nullable ``schedules.user_id UUID`` and ``schedules.builtin_key TEXT``
  columns, and
* the partial unique index ``uniq_schedules_builtin_per_user`` over
  ``(organization_id, COALESCE(user_id, zero), COALESCE(builtin_key, title))``
  ``WHERE is_system = true``.

The concurrency guarantee does not depend on knowing that constraint's name:
it is a transaction-scoped PostgreSQL advisory lock plus
``INSERT ... ON CONFLICT DO NOTHING``. There is deliberately no
check-then-insert race in application code — the database is the arbiter.

Idempotency
-----------
A second call for the same ``(organization_id, user_id)`` performs no INSERT
and no UPDATE, so every row and every timestamp (``created_at``,
``updated_at``, ``next_run_at``) stays byte-identical. Definition refreshes are
*not* performed by default: a per-user copy is written once and owned by the
user. An explicit ``refresh_actions=True`` upgrades an existing row's catalog-
owned columns (``actions``, ``request_template``, ``prompt``) in place; it
never touches identity, ownership, cadence, timestamps or run counters.

Canonical definitions
---------------------
The workflow prompts are not copied into this module. They are resolved at
seed time from their existing authoritative locations:

* ``daemon.prompts.system`` for the Learning Extraction prompt;
* ``daemon/prompts/cognitive.md`` plus :data:`COGNITIVE_CYCLE_INSTRUCTION` for
  Cognitive Planning.

Cadence values come from :mod:`lucent.settings`, the same source the daemon
uses. A prompt or cadence edit therefore flows to newly seeded users without a
second copy in this file that could silently diverge.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from lucent.db.pool import scoped_acquire, scoped_acquire_on
from lucent.logging import get_logger

logger = get_logger("builtin_workflows")

# Stable built-in identities. These are the durable keys recorded on every
# user's copy and must never change once rows exist.
BUILTIN_WORKFLOW_KEYS: tuple[str, ...] = (
    "cognitive_planning",
    "learning_extraction",
)

# Appended to the raw cognitive.md prompt. Kept here so both the per-user
# seeder and the daemon's cognitive cycle render the exact same instruction
# from one definition.
COGNITIVE_CYCLE_INSTRUCTION = (
    "Begin your cognitive cycle. Load state with list_active_work() and "
    "list_pending_requests(). Search for active goal memories with "
    "search_memories(type='goal', limit=20) and create requests for any "
    "unaddressed active goals. Call list_available_models() before "
    "assigning models to tasks. Perceive, reason, decide. Use request/task "
    "tools to create work items. Output a brief summary of your decisions."
)


@dataclass(frozen=True)
class BuiltinGateDefinition:
    """A deterministic eligibility gate, run as sequence order 0.

    The script runs in the approved ``lucent-api-client`` sandbox template
    with no model and no agent session. It emits one JSON object matching
    ``output_contract``; when its ``has_work`` result is false the shared
    flow gate stops the sequence before the model action at order 1.

    The script bodies are copied byte-for-byte from the two rows proved
    live by the script-tool-access verification. They are user-generic:
    identity is carried by the minted ``LUCENT_TOOL_ACCESS`` credential,
    which dispatch scopes to the user whose action declares the gateway,
    and the learning gate resolves its time window from
    ``LUCENT_LEARNING_SINCE``, an optional stdin envelope, or its
    documented seven-day fallback — never a stored per-user timestamp.
    """

    title: str
    script: str
    tools: tuple[str, ...]
    output_contract: dict[str, Any]
    description: str | None = None


# Approved sandbox template ``lucent-api-client``: python3 plus the Lucent
# MCP client, so a gate can call Lucent's own read-only tools.
GATE_SANDBOX_TEMPLATE_ID = "33fb09d7-ca68-46c6-9cb5-70de4b76c18a"

_COGNITIVE_PLANNING_GATE_SCRIPT = (
    '#!/usr/bin/env python3\n'
    '"""Planning-eligibility gate for the personal Cognitive Planning workflow.\n'
    '\n'
    "Emits one JSON object on stdout, validated against this task's\n"
    '``output_contract.json_schema`` and read by the shared flow gate\n'
    '(``path=has_work``, ``stop_value=false``, ``action=stop_flow``). When the\n'
    'gate resolves ``has_work`` to false the remaining sequence levels become\n'
    '``short_circuited`` and no model session is created.\n'
    '\n'
    "The gate asks Lucent's own MCP endpoint what the planner can actually work\n"
    'on by calling ``list_planning_targets`` — the canonical "what should the\n'
    'planner work on" view (active goal + first eligible active milestone, or an\n'
    'open-ended goal with no milestones, and no open request already targeting\n'
    'it).\n'
    '\n'
    'Transport contract (proved live by the script-tool-access verification):\n'
    '  * ``LUCENT_TOOL_ACCESS`` carries the short-lived API key minted for this\n'
    "    task's declared ``execution_config.tool_access``.\n"
    '  * ``LUCENT_MCP_URL`` carries the endpoint; the dispatcher sets\n'
    '    ``http://host.docker.internal:8766/mcp`` and this script falls back to\n'
    '    that same value when the variable is absent.\n'
    '  * The endpoint is MCP streamable HTTP JSON-RPC: POST ``initialize``, keep\n'
    '    the ``Mcp-Session-Id`` response header, POST ``notifications/initialized``,\n'
    '    then POST ``tools/call``. Responses are either a JSON body or an SSE\n'
    '    stream whose ``data:`` lines carry the JSON-RPC message.\n'
    '\n'
    'Failure semantics\n'
    '------------------\n'
    'A missing key, an unreachable endpoint, a non-2xx response, a JSON-RPC error\n'
    'or an unparseable payload is an ERROR, never a "no work" signal. The gate\n'
    'fails OPEN (``has_work=true``) so a broken fetch cannot silently suspend all\n'
    'planning, and reports ``source="fetch_error"`` with the verbatim error in\n'
    '``note`` and ``summary``. It never prints ``has_work=false`` because the call\n'
    'failed, and never reports a candidate set it did not fetch.\n'
    '\n'
    'Rejection coverage\n'
    '------------------\n'
    'This task declares only ``list_planning_targets``, so the gate asks that\n'
    'same call for the owner\'s ``rejection_processing`` count\n'
    '(``include_rejection_signal=true``). Rejected-but-uncleared requests are\n'
    'real pending work even though they are not goal milestones, so a positive\n'
    'count makes ``has_work`` true. The reported ``rejection_processing_count``\n'
    'is the observed number; ``-1`` appears only when the response carried no\n'
    'count (an older server answering with a bare list), never as a blanket\n'
    '"not observed" claim on a response that did carry one.\n'
    '"""\n'
    '\n'
    'import json\n'
    'import os\n'
    'import urllib.error\n'
    'import urllib.request\n'
    '\n'
    'SCRIPT_TOOL_ACCESS_ENV = "LUCENT_TOOL_ACCESS"\n'
    'SCRIPT_MCP_URL_ENV = "LUCENT_MCP_URL"\n'
    'SCRIPT_MCP_URL_DEFAULT = "http://host.docker.internal:8766/mcp"\n'
    'SCRIPT_PROTOCOL_VERSION = "2025-03-26"\n'
    'SCRIPT_HTTP_TIMEOUT_SECONDS = 30\n'
    'SCRIPT_ERROR_MAX_CHARS = 2000\n'
    'PLANNING_TOOL = "list_planning_targets"\n'
    '\n'
    '\n'
    'class FetchError(RuntimeError):\n'
    '    """The planning-target fetch could not be completed or understood."""\n'
    '\n'
    '\n'
    'def _post(url, token, payload, session_id=None):\n'
    '    """POST one JSON-RPC message; return (status, headers, body bytes)."""\n'
    '    request = urllib.request.Request(\n'
    '        url,\n'
    '        data=json.dumps(payload).encode("utf-8"),\n'
    '        method="POST",\n'
    '    )\n'
    '    request.add_header("Authorization", "Bearer " + token)\n'
    '    request.add_header("Content-Type", "application/json")\n'
    '    request.add_header("Accept", "application/json, text/event-stream")\n'
    '    if session_id:\n'
    '        request.add_header("Mcp-Session-Id", session_id)\n'
    '    try:\n'
    '        with urllib.request.urlopen(\n'
    '            request, timeout=SCRIPT_HTTP_TIMEOUT_SECONDS\n'
    '        ) as response:\n'
    '            return response.status, response.headers, response.read()\n'
    '    except urllib.error.HTTPError as exc:\n'
    '        body = ""\n'
    '        try:\n'
    '            body = exc.read().decode("utf-8", "replace").strip()\n'
    '        except Exception:  # noqa: BLE001 — the status is the primary signal\n'
    '            pass\n'
    '        detail = "HTTP %s from %s" % (exc.code, url)\n'
    '        if body:\n'
    '            detail += ": " + body\n'
    '        raise FetchError(detail) from exc\n'
    '    except Exception as exc:  # noqa: BLE001 — any transport failure fails open\n'
    '        raise FetchError("%s: %s" % (type(exc).__name__, exc)) from exc\n'
    '\n'
    '\n'
    'def _messages(status, headers, raw):\n'
    '    """Decode a JSON or SSE response body into a list of JSON-RPC messages."""\n'
    '    content_type = (headers.get("Content-Type") or "").lower()\n'
    '    text = raw.decode("utf-8", "replace").strip()\n'
    '    if "text/event-stream" in content_type:\n'
    '        messages = []\n'
    '        for line in text.splitlines():\n'
    '            if not line.startswith("data:"):\n'
    '                continue\n'
    '            chunk = line[len("data:"):].strip()\n'
    '            if not chunk:\n'
    '                continue\n'
    '            try:\n'
    '                messages.append(json.loads(chunk))\n'
    '            except ValueError:\n'
    '                continue\n'
    '        return messages\n'
    '    if not text:\n'
    '        return []\n'
    '    try:\n'
    '        parsed = json.loads(text)\n'
    '    except ValueError as exc:\n'
    '        raise FetchError(\n'
    '            "HTTP %s with an unparseable body: %s"\n'
    '            % (status, text[:SCRIPT_ERROR_MAX_CHARS])\n'
    '        ) from exc\n'
    '    return parsed if isinstance(parsed, list) else [parsed]\n'
    '\n'
    '\n'
    'def _jsonrpc_result(status, headers, raw, message_id):\n'
    '    for message in _messages(status, headers, raw):\n'
    '        if not isinstance(message, dict) or message.get("id") != message_id:\n'
    '            continue\n'
    '        error = message.get("error")\n'
    '        if error is not None:\n'
    '            raise FetchError(\n'
    '                "JSON-RPC error for %s: %s"\n'
    '                % (PLANNING_TOOL, json.dumps(error, sort_keys=True))\n'
    '            )\n'
    '        return message.get("result")\n'
    '    raise FetchError(\n'
    '        "no JSON-RPC response with id=%s from the MCP endpoint" % message_id\n'
    '    )\n'
    '\n'
    '\n'
    'def _result_text(result):\n'
    '    if not isinstance(result, dict):\n'
    '        return ""\n'
    '    content = result.get("content")\n'
    '    if isinstance(content, list):\n'
    '        parts = [\n'
    '            item.get("text")\n'
    '            for item in content\n'
    '            if isinstance(item, dict) and isinstance(item.get("text"), str)\n'
    '        ]\n'
    '        if parts:\n'
    '            return "\\n".join(parts)\n'
    '    return ""\n'
    '\n'
    '\n'
    'def _fetch_planning_targets(url, token):\n'
    '    """Call ``list_planning_targets``; return (targets, rejection_count).\n'
    '\n'
    '    Asks the same declared tool for the owner\'s rejection_processing\n'
    '    count, because rejected-but-uncleared requests are pending work the\n'
    '    goal listing does not represent. A bare-list answer (older server)\n'
    '    yields ``-1``: not observed, never a false zero.\n'
    '    """\n'
    '    initialize = {\n'
    '        "jsonrpc": "2.0",\n'
    '        "id": 1,\n'
    '        "method": "initialize",\n'
    '        "params": {\n'
    '            "protocolVersion": SCRIPT_PROTOCOL_VERSION,\n'
    '            "capabilities": {},\n'
    '            "clientInfo": {"name": "lucent-planning-gate", "version": "1"},\n'
    '        },\n'
    '    }\n'
    '    status, headers, raw = _post(url, token, initialize)\n'
    '    _jsonrpc_result(status, headers, raw, 1)\n'
    '    session_id = headers.get("Mcp-Session-Id")\n'
    '\n'
    '    # The notification has no id and no response body; a failure here is not\n'
    '    # fatal on its own — the tools/call below is the real check.\n'
    '    try:\n'
    '        _post(\n'
    '            url,\n'
    '            token,\n'
    '            {"jsonrpc": "2.0", "method": "notifications/initialized"},\n'
    '            session_id=session_id,\n'
    '        )\n'
    '    except FetchError:\n'
    '        pass\n'
    '\n'
    '    status, headers, raw = _post(\n'
    '        url,\n'
    '        token,\n'
    '        {\n'
    '            "jsonrpc": "2.0",\n'
    '            "id": 2,\n'
    '            "method": "tools/call",\n'
    '            "params": {\n'
    '                "name": PLANNING_TOOL,\n'
    '                "arguments": {"include_rejection_signal": True},\n'
    '            },\n'
    '        },\n'
    '        session_id=session_id,\n'
    '    )\n'
    '    result = _jsonrpc_result(status, headers, raw, 2)\n'
    '    if not isinstance(result, dict):\n'
    '        raise FetchError(\n'
    '            "tools/call for %s returned no result object" % PLANNING_TOOL\n'
    '        )\n'
    '    if result.get("isError"):\n'
    '        raise FetchError(\n'
    '            "%s was refused: %s"\n'
    '            % (PLANNING_TOOL, _result_text(result) or "isError with no text")\n'
    '        )\n'
    '\n'
    '    structured = result.get("structuredContent")\n'
    '    if isinstance(structured, dict) and isinstance(structured.get("result"), str'
    '):\n'
    '        payload_text = structured["result"]\n'
    '    else:\n'
    '        payload_text = _result_text(result)\n'
    '    try:\n'
    '        payload = json.loads(payload_text)\n'
    '    except ValueError as exc:\n'
    '        raise FetchError(\n'
    '            "%s returned a non-JSON payload: %s"\n'
    '            % (PLANNING_TOOL, payload_text[:SCRIPT_ERROR_MAX_CHARS])\n'
    '        ) from exc\n'
    '    if isinstance(payload, dict) and payload.get("error"):\n'
    '        raise FetchError(\n'
    '            "%s returned an error: %s" % (PLANNING_TOOL, payload["error"])\n'
    '        )\n'
    '    if isinstance(payload, dict) and isinstance(payload.get("targets"), list):\n'
    '        count = payload.get("rejection_processing_count")\n'
    '        if isinstance(count, bool) or not isinstance(count, int):\n'
    '            raise FetchError(\n'
    '                "%s returned no integer rejection_processing_count"\n'
    '                % PLANNING_TOOL\n'
    '            )\n'
    '        return payload["targets"], count\n'
    '    if isinstance(payload, list):\n'
    '        # Older server: the bare list carries no rejection signal, so the\n'
    '        # count is genuinely unobserved here.\n'
    '        return payload, -1\n'
    '    raise FetchError(\n'
    '        "%s returned %s, expected a list or a targets object"\n'
    '        % (PLANNING_TOOL, type(payload).__name__)\n'
    '    )\n'
    '\n'
    '\n'
    'def _target_is_work(target):\n'
    '    """A target is work when it carries an active milestone or is open-ended."""'
    '\n'
    '    if not isinstance(target, dict):\n'
    '        return True  # unrecognized shape: never suppress planning silently\n'
    '    active = target.get("active_milestone_indexes")\n'
    '    if isinstance(active, list) and active:\n'
    '        return True\n'
    '    total = target.get("total_milestones")\n'
    '    if total is None:\n'
    '        return True  # open-ended goal: no milestones at all\n'
    '    try:\n'
    '        return int(total) == 0\n'
    '    except (TypeError, ValueError):\n'
    '        return True  # unknown shape: fail open\n'
    '\n'
    '\n'
    'def _success_output(targets, rejection_count):\n'
    '    candidate_ids = []\n'
    '    skipped = []\n'
    '    qualifying = 0\n'
    '    for target in targets:\n'
    '        goal_id = None\n'
    '        worked = _target_is_work(target)\n'
    '        if isinstance(target, dict):\n'
    '            raw_id = (\n'
    '                target.get("goal_id")\n'
    '                or target.get("goal_memory_id")\n'
    '                or target.get("id")\n'
    '            )\n'
    '            goal_id = str(raw_id) if raw_id else None\n'
    '        if worked:\n'
    '            qualifying += 1\n'
    '            if goal_id:\n'
    '                candidate_ids.append(goal_id)\n'
    '            else:\n'
    '                skipped.append([None, "missing_goal_id"])\n'
    '        else:\n'
    '            skipped.append([goal_id, "no_active_milestone"])\n'
    '\n'
    '    if rejection_count >= 0:\n'
    '        note = (\n'
    '            "rejection_processing_count=%d observed via %s "\n'
    '            "(include_rejection_signal=true); has_work is true when any "\n'
    '            "candidate goal or rejection_processing request exists."\n'
    '            % (rejection_count, PLANNING_TOOL)\n'
    '        )\n'
    '    else:\n'
    '        note = (\n'
    '            "rejection_processing_count is -1 because %s answered with a "\n'
    '            "bare list and carried no count; rejection_processing work was "\n'
    '            "NOT observed this cycle." % PLANNING_TOOL\n'
    '        )\n'
    '    return {\n'
    '        "has_work": qualifying > 0 or rejection_count > 0,\n'
    '        "candidate_count": len(candidate_ids),\n'
    '        "candidate_goal_ids": candidate_ids,\n'
    '        "rejection_processing_count": rejection_count,\n'
    '        "skipped": skipped,\n'
    '        "source": PLANNING_TOOL,\n'
    '        "summary": (\n'
    '            "planning gate: %d candidate goal(s), %d rejection_processing "\n'
    '            "request(s) from %s"\n'
    '            % (len(candidate_ids), rejection_count, PLANNING_TOOL)\n'
    '        ),\n'
    '        "note": note,\n'
    '    }\n'
    '\n'
    '\n'
    'def _error_output(error):\n'
    '    detail = str(error)\n'
    '    if len(detail) > SCRIPT_ERROR_MAX_CHARS:\n'
    '        detail = detail[:SCRIPT_ERROR_MAX_CHARS] + "...(truncated)"\n'
    '    return {\n'
    '        "has_work": True,\n'
    '        "candidate_count": 0,\n'
    '        "candidate_goal_ids": [],\n'
    '        "rejection_processing_count": -1,\n'
    '        "skipped": [],\n'
    '        "source": "fetch_error",\n'
    '        "summary": (\n'
    '            "planning gate: fetch of %s FAILED, failing open (has_work=true): %s'
    '"\n'
    '            % (PLANNING_TOOL, detail)\n'
    '        ),\n'
    '        "note": (\n'
    '            "The planning-target fetch did not succeed. has_work=true is a "\n'
    '            "fail-open decision, NOT an observed candidate set. Verbatim error: '
    '"\n'
    '            + detail\n'
    '        ),\n'
    '    }\n'
    '\n'
    '\n'
    'def main():\n'
    '    try:\n'
    '        token = (os.environ.get(SCRIPT_TOOL_ACCESS_ENV) or "").strip()\n'
    '        if not token:\n'
    '            raise FetchError(\n'
    '                "missing %s: no tool-access key was injected"\n'
    '                % SCRIPT_TOOL_ACCESS_ENV\n'
    '            )\n'
    '        url = (os.environ.get(SCRIPT_MCP_URL_ENV) or "").strip()\n'
    '        if not url:\n'
    '            url = SCRIPT_MCP_URL_DEFAULT\n'
    '        targets, rejection_count = _fetch_planning_targets(url, token)\n'
    '        output = _success_output(targets, rejection_count)\n'
    '    except Exception as error:  # noqa: BLE001 — every failure fails open, loudl'
    'y\n'
    '        output = _error_output(error)\n'
    '    print(json.dumps(output, sort_keys=True))\n'
    '    return 0\n'
    '\n'
    '\n'
    'if __name__ == "__main__":\n'
    '    raise SystemExit(main())\n'
)
_COGNITIVE_PLANNING_GATE = BuiltinGateDefinition(
    title='Planning-eligibility gate (no model)',
    script=_COGNITIVE_PLANNING_GATE_SCRIPT,
    tools=('list_planning_targets',),
    output_contract={'gate': {'path': 'has_work', 'action': 'stop_flow', 'stop_value': False},
 'on_failure': 'fail',
 'json_schema': {'type': 'object',
                 'required': ['has_work',
                              'candidate_count',
                              'candidate_goal_ids',
                              'rejection_processing_count',
                              'skipped',
                              'source',
                              'summary'],
                 'properties': {'note': {'type': 'string'},
                                'source': {'type': 'string'},
                                'skipped': {'type': 'array'},
                                'summary': {'type': 'string'},
                                'has_work': {'type': 'boolean'},
                                'candidate_count': {'type': 'integer'},
                                'candidate_goal_ids': {'type': 'array',
                                                       'items': {'type': 'string'}},
                                'rejection_processing_count': {'type': 'integer'}}}},
)

_LEARNING_EXTRACTION_GATE_SCRIPT = (
    '#!/usr/bin/env python3\n'
    '"""Learning Extraction eligibility gate — real minted-key fetch.\n'
    '\n'
    'The gate carries no candidate payload of its own. When the runner provides the\n'
    'short-lived script-tool credential (``LUCENT_TOOL_ACCESS``) and\n'
    '``LUCENT_MCP_URL``, it calls two read-only Lucent MCP tools over Streamable\n'
    'HTTP:\n'
    '\n'
    '  * ``search_memories`` pages through memories whose tags intersect the\n'
    '    include set; the parts of the live predicate the tool cannot express\n'
    '    (NOT ``lesson-extracted``, NOT heartbeat/state/telemetry, lifecycle\n'
    '    ``active``, ``updated_at >= since``) are applied here.\n'
    '  * ``analyze_tool_failure_patterns(since_days=14, min_failures=3, limit=100)``\n'
    '    counts repeated failure groups from the operational audit log.\n'
    '\n'
    'Predicate source: ``src/lucent/db/schedules.py:learning_extraction_has_work``.\n'
    '\n'
    "``since``: the live SQL windows on the schedule's last completed run, falling\n"
    "back to ``now() - interval '7 days'``. The minted key may call only the two\n"
    'declared tools and neither exposes ``schedule_runs``, so this gate uses the\n'
    'same 7-day fallback, and honours ``LUCENT_LEARNING_SINCE`` (ISO-8601) or a\n'
    '``since`` field in an optional stdin envelope when one is supplied.\n'
    '\n'
    'Failure semantics: a token/network/parse failure is an ERROR that fails OPEN —\n'
    '``has_work=true``, ``source="fetch_error"``, the verbatim error in ``summary``\n'
    'and ``note`` — so a broken fetch can never silently suspend learning\n'
    'extraction. ``has_work=false`` is emitted only after a successful fetch that\n'
    'found no eligible work.\n'
    '"""\n'
    '\n'
    'from __future__ import annotations\n'
    '\n'
    'import asyncio\n'
    'import contextlib\n'
    'import datetime\n'
    'import inspect\n'
    'import json\n'
    'import os\n'
    'import sys\n'
    '\n'
    'INCLUDE_TAGS = frozenset({\n'
    '    "daemon-result",\n'
    '    "rejection-lesson",\n'
    '    "feedback-rejected",\n'
    '    "feedback-approved",\n'
    '    "validated",\n'
    '})\n'
    'EXCLUDED_TAGS = frozenset({"heartbeat", "state", "telemetry"})\n'
    '\n'
    'DEFAULT_MCP_URL = "http://host.docker.internal:8766/mcp"\n'
    'DEFAULT_SINCE_DAYS = 7\n'
    'PAGE_SIZE = 50          # search_memories caps limit at 50\n'
    'MAX_PAGES = 20          # 1000 rows; beyond this the count is a lower bound\n'
    'AUDIT_SINCE_DAYS = 14\n'
    'AUDIT_MIN_FAILURES = 3\n'
    'AUDIT_LIMIT = 100       # analyze_tool_failure_patterns caps limit at 100\n'
    'CALL_TIMEOUT_SECONDS = 120\n'
    '# analyze_tool_failure_patterns returns full evidence per pattern; 100 patterns\n'
    "# can exceed the MCP client's 1 MiB default SSE event limit.\n"
    'MAX_SSE_EVENT_BYTES = 16 * 1024 * 1024\n'
    '\n'
    '\n'
    'def _emit(payload: dict) -> None:\n'
    '    print(json.dumps(payload, sort_keys=True))\n'
    '\n'
    '\n'
    'def _parse_dt(value: object) -> datetime.datetime | None:\n'
    '    if not value:\n'
    '        return None\n'
    '    text = str(value).strip().replace("Z", "+00:00")\n'
    '    try:\n'
    '        parsed = datetime.datetime.fromisoformat(text)\n'
    '    except (TypeError, ValueError):\n'
    '        return None\n'
    '    if parsed.tzinfo is None:\n'
    '        parsed = parsed.replace(tzinfo=datetime.timezone.utc)\n'
    '    return parsed\n'
    '\n'
    '\n'
    'def _stdin_since() -> object:\n'
    '    """Return a ``since`` hint from an optional stdin envelope, never block."""\n'
    '    try:\n'
    '        stream = sys.stdin\n'
    '        if stream is None or stream.closed:\n'
    '            return None\n'
    '        import select\n'
    '\n'
    '        readable, _, _ = select.select([stream], [], [], 0)\n'
    '        if not readable:\n'
    '            return None\n'
    '        raw = stream.read()\n'
    '    except Exception:  # noqa: BLE001 — an absent hint is not an error\n'
    '        return None\n'
    '    raw = (raw or "").strip()\n'
    '    if not raw:\n'
    '        return None\n'
    '    try:\n'
    '        data = json.loads(raw)\n'
    '    except ValueError:\n'
    '        return None\n'
    '    if isinstance(data, dict) and isinstance(data.get("payload"), dict):\n'
    '        data = data["payload"]\n'
    '    if isinstance(data, dict):\n'
    '        return data.get("since")\n'
    '    return None\n'
    '\n'
    '\n'
    'def _resolve_since() -> datetime.datetime:\n'
    '    dt = _parse_dt(os.environ.get("LUCENT_LEARNING_SINCE"))\n'
    '    if dt is None:\n'
    '        dt = _parse_dt(_stdin_since())\n'
    '    if dt is not None:\n'
    '        return dt\n'
    '    return datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(\n'
    '        days=DEFAULT_SINCE_DAYS\n'
    '    )\n'
    '\n'
    '\n'
    'def _result_text(result: object) -> str:\n'
    '    parts = []\n'
    '    for item in getattr(result, "content", None) or []:\n'
    '        text = getattr(item, "text", None)\n'
    '        if isinstance(text, str):\n'
    '            parts.append(text)\n'
    '    if parts:\n'
    '        return "\\n".join(parts)\n'
    '    structured = getattr(result, "structuredContent", None)\n'
    '    if structured is None:\n'
    '        structured = getattr(result, "structured_content", None)\n'
    '    if structured is not None:\n'
    '        try:\n'
    '            return json.dumps(structured, default=str)\n'
    '        except Exception:  # noqa: BLE001\n'
    '            return str(structured)\n'
    '    return ""\n'
    '\n'
    '\n'
    'def _widen_sse_event_limit() -> None:\n'
    '    """Widen the client-side SSE event cap when the SDK hardcodes it.\n'
    '\n'
    '    ``mcp`` 2.1.1 (the version in ``lucent-sandbox:base``) constructs\n'
    "    ``httpx2``'s ``EventSource`` without a size argument, so the 1 MiB default\n"
    '    applies and a 100-pattern audit response aborts the stream with\n'
    '    "SSE stream ended without a response". Newer SDKs expose\n'
    '    ``max_sse_event_size`` on the transport; this covers the older one.\n'
    '    """\n'
    '    try:\n'
    '        import mcp.client.streamable_http as sh\n'
    '\n'
    '        original = getattr(sh, "EventSource", None)\n'
    '        if original is None or getattr(original, "_lucent_widened", False):\n'
    '            return\n'
    '        try:\n'
    '            params = inspect.signature(original.__init__).parameters\n'
    '        except (TypeError, ValueError):\n'
    '            return\n'
    '        if "max_event_size" not in params:\n'
    '            return\n'
    '\n'
    '        class _WidenedEventSource(original):  # type: ignore[misc, valid-type]\n'
    '            _lucent_widened = True\n'
    '\n'
    '            def __init__(self, response, max_event_size=MAX_SSE_EVENT_BYTES):\n'
    '                super().__init__(response, max_event_size=max_event_size)\n'
    '\n'
    '        _WidenedEventSource.__name__ = original.__name__\n'
    '        sh.EventSource = _WidenedEventSource\n'
    '    except Exception:  # noqa: BLE001 — patching is best-effort\n'
    '        return\n'
    '\n'
    '\n'
    '@contextlib.asynccontextmanager\n'
    'async def _session():\n'
    '    """Open an authenticated Streamable HTTP MCP session to Lucent."""\n'
    '    try:\n'
    '        from mcp import ClientSession\n'
    '    except ImportError as exc:\n'
    '        raise RuntimeError(f"the mcp client package is unavailable: {exc}") from'
    ' exc\n'
    '\n'
    '    _widen_sse_event_limit()\n'
    '    try:\n'
    '        from mcp.client.streamable_http import (\n'
    '            create_mcp_http_client,\n'
    '            streamable_http_client,\n'
    '        )\n'
    '\n'
    '        modern = True\n'
    '    except ImportError:  # older SDK exposes the differently-named helper\n'
    '        from mcp.client.streamable_http import streamablehttp_client  # type: ig'
    'nore\n'
    '\n'
    '        modern = False\n'
    '\n'
    '    url = os.environ.get("LUCENT_MCP_URL") or DEFAULT_MCP_URL\n'
    '    key = os.environ.get("LUCENT_TOOL_ACCESS")\n'
    '    if not key:\n'
    '        raise RuntimeError(\n'
    '            "LUCENT_TOOL_ACCESS is not set: no minted script-tool credential"\n'
    '        )\n'
    '    headers = {"Authorization": f"Bearer {key}"}\n'
    '\n'
    '    async with contextlib.AsyncExitStack() as stack:\n'
    '        if modern:\n'
    '            http_client = await stack.enter_async_context(\n'
    '                create_mcp_http_client(headers=headers)\n'
    '            )\n'
    '            try:\n'
    '                streams = await stack.enter_async_context(\n'
    '                    streamable_http_client(\n'
    '                        url,\n'
    '                        http_client=http_client,\n'
    '                        max_sse_event_size=MAX_SSE_EVENT_BYTES,\n'
    '                    )\n'
    '                )\n'
    '            except TypeError:\n'
    '                # Older SDKs do not accept max_sse_event_size. Keep the call\n'
    '                # working; a >1 MiB audit response will then fail OPEN rather\n'
    '                # than abort the gate.\n'
    '                streams = await stack.enter_async_context(\n'
    '                    streamable_http_client(url, http_client=http_client)\n'
    '                )\n'
    '        else:\n'
    '            streams = await stack.enter_async_context(\n'
    '                streamablehttp_client(url, headers=headers)\n'
    '            )\n'
    '        read_stream, write_stream = streams[0], streams[1]\n'
    '        session = await stack.enter_async_context(\n'
    '            ClientSession(read_stream, write_stream)\n'
    '        )\n'
    '        await session.initialize()\n'
    '        yield session\n'
    '\n'
    '\n'
    'async def _call_tool(session, name: str, arguments: dict) -> dict:\n'
    '    try:\n'
    '        result = await asyncio.wait_for(\n'
    '            session.call_tool(name, arguments), timeout=CALL_TIMEOUT_SECONDS\n'
    '        )\n'
    '    except asyncio.TimeoutError as exc:\n'
    '        raise RuntimeError(\n'
    '            f"{name} timed out after {CALL_TIMEOUT_SECONDS}s"\n'
    '        ) from exc\n'
    '    text = _result_text(result)\n'
    '    if getattr(result, "isError", False) or getattr(result, "is_error", False):\n'
    '        raise RuntimeError(f"{name} returned an error result: {text[:500]}")\n'
    '    if not text.strip():\n'
    '        raise RuntimeError(f"{name} returned an empty result")\n'
    '    try:\n'
    '        payload = json.loads(text)\n'
    '    except ValueError as exc:\n'
    '        raise RuntimeError(\n'
    '            f"{name} returned non-JSON output: {exc}; "\n'
    '            f"first 300 chars: {text[:300]!r}"\n'
    '        ) from exc\n'
    '    if isinstance(payload, dict) and payload.get("error"):\n'
    '        raise RuntimeError(f"{name} reported an error: {payload[\'error\']}")\n'
    '    return payload\n'
    '\n'
    '\n'
    'def _is_eligible(row: object, since: datetime.datetime | None) -> bool:\n'
    '    """The client-side half of the live learning-extraction predicate."""\n'
    '    if not isinstance(row, dict):\n'
    '        return False\n'
    '    if row.get("deleted_at"):\n'
    '        return False\n'
    '    stage = row.get("lifecycle_stage")\n'
    '    if stage is not None and str(stage) != "active":\n'
    '        return False\n'
    '    raw_tags = row.get("tags") or []\n'
    '    tags = {str(tag).strip().lower() for tag in raw_tags if tag}\n'
    '    if not (tags & INCLUDE_TAGS):\n'
    '        return False\n'
    '    if "lesson-extracted" in tags:\n'
    '        return False\n'
    '    if tags & EXCLUDED_TAGS:\n'
    '        return False\n'
    '    if since is not None:\n'
    '        updated = _parse_dt(row.get("updated_at"))\n'
    '        if updated is None or updated < since:\n'
    '            return False\n'
    '    return True\n'
    '\n'
    '\n'
    'async def _fetch_memories(session, since, state: dict) -> None:\n'
    '    offset = 0\n'
    '    pages = 0\n'
    '    while True:\n'
    '        payload = await _call_tool(\n'
    '            session,\n'
    '            "search_memories",\n'
    '            {\n'
    '                "tags": sorted(INCLUDE_TAGS),\n'
    '                "limit": PAGE_SIZE,\n'
    '                "offset": offset,\n'
    '                "include_archived": False,\n'
    '            },\n'
    '        )\n'
    '        memories = payload.get("memories") if isinstance(payload, dict) else Non'
    'e\n'
    '        if not isinstance(memories, list):\n'
    '            raise RuntimeError("search_memories returned no \'memories\' list")\n'
    '        if state["total_matching"] is None and isinstance(\n'
    '            payload.get("total_count"), int\n'
    '        ):\n'
    '            state["total_matching"] = payload["total_count"]\n'
    '        for row in memories:\n'
    '            if not _is_eligible(row, since):\n'
    '                continue\n'
    '            state["accepted"] += 1\n'
    '            memory_id = row.get("id") or row.get("memory_id")\n'
    '            if memory_id:\n'
    '                state["ids"].append(str(memory_id))\n'
    '        pages += 1\n'
    '        offset += len(memories)\n'
    '        if not memories or not payload.get("has_more"):\n'
    '            return\n'
    '        if pages >= MAX_PAGES:\n'
    '            state["memories_truncated"] = True\n'
    '            return\n'
    '\n'
    '\n'
    'async def _fetch_audit(session, state: dict) -> None:\n'
    '    payload = await _call_tool(\n'
    '        session,\n'
    '        "analyze_tool_failure_patterns",\n'
    '        {\n'
    '            "since_days": AUDIT_SINCE_DAYS,\n'
    '            "min_failures": AUDIT_MIN_FAILURES,\n'
    '            "limit": AUDIT_LIMIT,\n'
    '        },\n'
    '    )\n'
    '    patterns = payload.get("patterns") if isinstance(payload, dict) else None\n'
    '    if not isinstance(patterns, list):\n'
    '        raise RuntimeError(\n'
    '            "analyze_tool_failure_patterns returned no \'patterns\' list"\n'
    '        )\n'
    '    state["audit"] = len(patterns)\n'
    '    state["audit_capped"] = len(patterns) >= AUDIT_LIMIT\n'
    '\n'
    '\n'
    'async def _run(state: dict) -> None:\n'
    '    since = _resolve_since()\n'
    '    async with _session() as session:\n'
    '        await _fetch_memories(session, since, state)\n'
    '        await _fetch_audit(session, state)\n'
    '\n'
    '\n'
    'def _emit_success(state: dict) -> None:\n'
    '    accepted = state["accepted"]\n'
    '    audit = state["audit"]\n'
    '    summary = (\n'
    '        "learning gate: %d unextracted memory record(s), "\n'
    '        "%d audit failure group(s)" % (accepted, audit)\n'
    '    )\n'
    '    lower_bounds = []\n'
    '    if state["memories_truncated"]:\n'
    '        lower_bounds.append(\n'
    '            "memory pagination stopped at %d pages x %d results while "\n'
    '            "has_more remained true (search reported total_count=%s), so "\n'
    '            "candidate_count is a LOWER BOUND"\n'
    '            % (MAX_PAGES, PAGE_SIZE, state["total_matching"])\n'
    '        )\n'
    '    if state["audit_capped"]:\n'
    '        lower_bounds.append(\n'
    '            "audit patterns reached the %d-pattern limit; this is expected and "'
    '\n'
    '            "does not reduce coverage — the distinct {tool_name, failure_class} '
    'set "\n'
    '            "is complete below the cap. Do not re-call with a larger limit." % A'
    'UDIT_LIMIT\n'
    '        )\n'
    '    payload = {\n'
    '        "has_work": accepted > 0 or audit > 0,\n'
    '        "candidate_count": accepted,\n'
    '        "candidate_ids": state["ids"],\n'
    '        "audit_pattern_count": audit,\n'
    '        "source": "mcp_fetch",\n'
    '        "summary": summary,\n'
    '    }\n'
    '    if lower_bounds:\n'
    '        payload["summary"] = summary + " — " + "; ".join(lower_bounds)\n'
    '        payload["note"] = (\n'
    '            "; ".join(lower_bounds)\n'
    '            + ". The reported integers are minimums, not exact totals."\n'
    '        )\n'
    '    _emit(payload)\n'
    '\n'
    '\n'
    'def _error_chain(exc: BaseException) -> str:\n'
    '    """Render the real error, unwrapping AnyIO/MCP TaskGroup wrappers.\n'
    '\n'
    '    The MCP client runs requests inside an AnyIO TaskGroup, so almost every\n'
    '    transport failure arrives as ``ExceptionGroup: unhandled errors in a\n'
    '    TaskGroup``. Reporting that wrapper alone would hide the verbatim cause\n'
    '    (for example ``MCPError: SSE stream failed: ...``), so walk the sub-\n'
    '    exceptions and cause/context chain and join the messages.\n'
    '    """\n'
    '    parts: list[str] = []\n'
    '    seen: set[int] = set()\n'
    '    current: BaseException | None = exc\n'
    '    while current is not None and id(current) not in seen:\n'
    '        seen.add(id(current))\n'
    '        label = f"{type(current).__name__}: {current}"\n'
    '        if label not in parts:\n'
    '            parts.append(label)\n'
    '        subs = getattr(current, "exceptions", None)\n'
    '        if subs:\n'
    '            current = subs[0]\n'
    '            continue\n'
    '        nxt = getattr(current, "__cause__", None) or getattr(\n'
    '            current, "__context__", None\n'
    '        )\n'
    '        current = nxt if nxt is not None and nxt is not current else None\n'
    '    return " <- ".join(parts)\n'
    '\n'
    '\n'
    'def _fail_open(exc: BaseException, state: dict) -> None:\n'
    '    detail = _error_chain(exc)\n'
    '    _emit({\n'
    '        "has_work": True,\n'
    '        "candidate_count": state["accepted"],\n'
    '        "candidate_ids": state["ids"],\n'
    '        "audit_pattern_count": state["audit"],\n'
    '        "source": "fetch_error",\n'
    '        "summary": "learning gate: fetch failed — " + detail\n'
    '                   + " (has_work=true, fail open)",\n'
    '        "note": (\n'
    '            "The minted-key fetch did not complete. Failing OPEN so a broken "\n'
    '            "fetch cannot silently suspend learning extraction. Verbatim "\n'
    '            "error: " + detail\n'
    '        ),\n'
    '    })\n'
    '\n'
    '\n'
    'def _new_state() -> dict:\n'
    '    return {\n'
    '        "accepted": 0,\n'
    '        "ids": [],\n'
    '        "audit": 0,\n'
    '        "memories_truncated": False,\n'
    '        "audit_capped": False,\n'
    '        "total_matching": None,\n'
    '    }\n'
    '\n'
    '\n'
    'def main() -> int:\n'
    '    state = _new_state()\n'
    '    try:\n'
    '        asyncio.run(_run(state))\n'
    '    except BaseException as exc:  # noqa: BLE001 — every failure fails open\n'
    '        if isinstance(exc, (KeyboardInterrupt, SystemExit)):\n'
    '            raise\n'
    '        _fail_open(exc, state)\n'
    '        return 0\n'
    '    _emit_success(state)\n'
    '    return 0\n'
    '\n'
    '\n'
    'if __name__ == "__main__":\n'
    '    raise SystemExit(main())\n'
)
_LEARNING_EXTRACTION_GATE = BuiltinGateDefinition(
    title='Learning-extraction eligibility gate (no model)',
    description=(
        "Deterministic eligibility gate (no model). Uses the minted script-tool "
        "credential to fetch the candidate set over Lucent's MCP endpoint: pages "
        "search_memories through memories whose tags intersect the learning set "
        "(excluding lesson-extracted/heartbeat/state/telemetry client-side, "
        "lifecycle active, updated_at >= since) and counts "
        "analyze_tool_failure_patterns(since_days=14, min_failures=3, limit=100) "
        "groups. Emits "
        "has_work and the shared flow gate short-circuits the remaining sequence "
        "when it is false. Any token/network/parse failure fails OPEN "
        "(has_work=true, source=fetch_error, verbatim error)."
    ),
    script=_LEARNING_EXTRACTION_GATE_SCRIPT,
    tools=('search_memories', 'analyze_tool_failure_patterns',),
    output_contract={'gate': {'path': 'has_work', 'action': 'stop_flow', 'stop_value': False},
 'on_failure': 'fail',
 'json_schema': {'type': 'object',
                 'required': ['has_work',
                              'candidate_count',
                              'candidate_ids',
                              'audit_pattern_count',
                              'source',
                              'summary'],
                 'properties': {'note': {'type': 'string'},
                                'source': {'type': 'string'},
                                'summary': {'type': 'string'},
                                'has_work': {'type': 'boolean'},
                                'candidate_ids': {'type': 'array',
                                                  'items': {'type': 'string'}},
                                'candidate_count': {'type': 'integer'},
                                'audit_pattern_count': {'type': 'integer'}}}},
)


@dataclass(frozen=True)
class BuiltinWorkflowDefinition:
    """One built-in workflow and where its prompt text comes from."""

    key: str
    title: str
    description: str
    agent_type: str
    schedule_type: str
    interval_seconds: int | None = None
    cron_expression: str | None = None
    startup_offset_seconds: int = 0
    allow_concurrent: bool = False
    # Exactly one prompt source is set.
    prompt_attribute: str | None = None
    prompt_path: str | None = None
    # Optional deterministic eligibility gate, run as sequence order 0 before
    # the model action at sequence order 1. Its ``has_work`` result short-
    # circuits the model action when false (``dependency_policy: strict``).
    gate: BuiltinGateDefinition | None = None


def _repo_root() -> Path:
    """Return the repository root for both source checkouts and containers."""
    return Path(__file__).resolve().parents[2]


def _resolve_repo_path(relative: str) -> Path:
    for candidate in (_repo_root() / relative, Path("/app") / relative):
        if candidate.is_file():
            return candidate
    return _repo_root() / relative


def build_cognitive_schedule_prompt(cognitive_prompt_path: Path | None = None) -> str:
    """Render the Cognitive Planning schedule prompt from its canonical file."""
    path = cognitive_prompt_path or _resolve_repo_path("daemon/prompts/cognitive.md")
    cognitive = path.read_text() if path.is_file() else ""
    return f"{cognitive}\n\n{COGNITIVE_CYCLE_INSTRUCTION}"


def _load_prompt(definition: BuiltinWorkflowDefinition) -> str:
    """Resolve a definition's prompt from its single authoritative source."""
    if definition.prompt_attribute:
        import importlib

        try:
            module = importlib.import_module("daemon.prompts.system")
        except Exception as exc:  # pragma: no cover - deployment wiring error
            raise RuntimeError(
                "Cannot seed built-in workflows: the canonical prompt module "
                "'daemon.prompts.system' is not importable. The daemon package "
                "ships alongside lucent; a missing module means the deployment "
                "is incomplete."
            ) from exc
        value = getattr(module, definition.prompt_attribute, None)
        if not isinstance(value, str):
            raise RuntimeError(
                "Cannot seed built-in workflows: canonical prompt "
                f"'daemon.prompts.system.{definition.prompt_attribute}' is "
                "missing. Refusing to seed a workflow with an empty prompt."
            )
        return value

    if definition.prompt_path:
        path = _resolve_repo_path(definition.prompt_path)
        if not path.is_file():
            raise RuntimeError(
                "Cannot seed built-in workflows: canonical prompt file "
                f"'{definition.prompt_path}' was not found under {_repo_root()}."
            )
        prompt = path.read_text()
        if definition.key == "cognitive_planning":
            return f"{prompt}\n\n{COGNITIVE_CYCLE_INSTRUCTION}"
        return prompt

    raise RuntimeError(
        f"Built-in workflow '{definition.key}' declares no prompt source."
    )


def builtin_workflow_definitions(
    organization_id: UUID | str,
) -> tuple[BuiltinWorkflowDefinition, ...]:
    """Return the built-in workflow set for one organization.

    Cadences are read from ``lucent.settings`` (per-org overridable), matching
    the daemon's cadence source, so an operator tuning an interval changes what
    new users are seeded with.
    """
    from lucent import settings

    org = str(organization_id)
    return (
        BuiltinWorkflowDefinition(
            key="cognitive_planning",
            title="Cognitive Planning",
            description=(
                "Autonomous planning cycle — perceive state, reason about "
                "priorities, create requests and tasks to drive work forward. "
                "Short-circuits with schedule.skipped when cheap state probes "
                "find no actionable planning signals."
            ),
            agent_type="lucent",
            schedule_type="interval",
            interval_seconds=settings.daemon_interval_minutes(
                organization_id=org
            )
            * 60,
            allow_concurrent=True,
            prompt_path="daemon/prompts/cognitive.md",
            gate=_COGNITIVE_PLANNING_GATE,
        ),
        BuiltinWorkflowDefinition(
            key="learning_extraction",
            title="Learning Extraction",
            description=(
                "Process recent work results and feedback into small, focused "
                "technical memories, or update the relevant skill, agent, or "
                "tool. Prefer several precise memories over one broad one: "
                "memories are retrieved by semantic similarity, so a narrow "
                "memory about one system retrieves better than a large merged "
                "one. Record durable facts only — never a report of the run "
                "itself. Short-circuits with schedule.skipped when there are "
                "no unextracted recent result or feedback memories."
            ),
            agent_type="reflection",
            schedule_type="interval",
            interval_seconds=settings.daemon_learning_minutes(
                organization_id=org
            )
            * 60,
            prompt_attribute="LEARNING_EXTRACTION_PROMPT",
            gate=_LEARNING_EXTRACTION_GATE,
        ),
    )


_INSERT_SQL = """
    INSERT INTO schedules (
        title, organization_id, description, agent_type, schedule_type,
        interval_seconds, cron_expression, next_run_at, prompt,
        created_by, user_id, is_system, builtin_key, enabled, trigger_type,
        trigger_config, request_template, actions, review_instructions
    )
    VALUES (
        $1, $2::uuid, $3, $4, $5,
        $6, $7, $8, $9,
        $10::uuid, $11::uuid, true, $12, true, 'schedule',
        ($13::text)::jsonb, ($14::text)::jsonb, ($15::text)::jsonb, $16
    )
    ON CONFLICT DO NOTHING
    RETURNING id
"""


def _request_template(definition: BuiltinWorkflowDefinition) -> dict[str, Any]:
    """Return the catalog's request template for one built-in workflow."""
    return {
        "title_prefix": "[Scheduled]",
        "title": definition.title,
        "description": definition.description,
        "dependency_policy": "strict",
    }


def _action_sequence(
    definition: BuiltinWorkflowDefinition, prompt: str
) -> list[dict[str, Any]]:
    """Return the catalog's ordered actions for one built-in workflow."""
    actions: list[dict[str, Any]] = []
    if definition.gate is not None:
        gate = definition.gate
        gate_action: dict[str, Any] = {
            "action_type": "task",
            "task_kind": "script",
            "title": gate.title,
            # No agent_type: a script step owns no agent. Stamping one here is
            # what made a gate read as a "lucent" agent downstream, and it is
            # the field migration 182 strips from rows already on disk. The
            # catalog must not re-inject it on the next --refresh-actions.
            "sequence_order": 0,
            "sandbox_template_id": GATE_SANDBOX_TEMPLATE_ID,
            "execution_config": {
                "source": "inline",
                "interpreter": "python3",
                "script": gate.script,
                "tool_access": {"tools": list(gate.tools)},
            },
            "output_contract": gate.output_contract,
        }
        if gate.description is not None:
            gate_action["description"] = gate.description
        actions.append(gate_action)

    actions.append(
        {
            "action_type": "task",
            "title": definition.title,
            "description": prompt,
            "agent_type": definition.agent_type,
            "sequence_order": 1 if definition.gate is not None else 0,
        }
    )
    return actions


def catalog_sync_values(
    organization_id: UUID | str,
) -> dict[str, dict[str, str]]:
    """Return the catalog-owned columns for every built-in workflow.

    Keys are ``builtin_key`` values; the inner mapping holds ``prompt``,
    ``request_template`` and ``actions`` exactly as a newly seeded row would
    carry them (the latter two as JSON strings, ready for a ``::jsonb`` cast).
    A refresh rewrites only these three columns.
    """
    values: dict[str, dict[str, str]] = {}
    for definition in builtin_workflow_definitions(organization_id):
        prompt = _load_prompt(definition)
        values[definition.key] = {
            "prompt": prompt,
            "request_template": json.dumps(_request_template(definition)),
            "actions": json.dumps(_action_sequence(definition, prompt)),
        }
    return values


def _row_values(
    definition: BuiltinWorkflowDefinition,
    organization_id: str,
    user_id: str,
    now: datetime,
) -> tuple[Any, ...]:
    prompt = _load_prompt(definition)

    trigger_config: dict[str, Any] = {
        "schedule_type": definition.schedule_type,
        "timezone": "UTC",
    }
    if definition.interval_seconds is not None:
        trigger_config["interval_seconds"] = definition.interval_seconds
    if definition.cron_expression is not None:
        trigger_config["cron_expression"] = definition.cron_expression
    if definition.allow_concurrent:
        trigger_config["allow_concurrent"] = True

    request_template = _request_template(definition)
    actions = _action_sequence(definition, prompt)

    if definition.schedule_type == "interval" and definition.interval_seconds:
        next_run_at = now + timedelta(
            seconds=definition.interval_seconds + definition.startup_offset_seconds
        )
    else:
        next_run_at = now + timedelta(minutes=5)

    return (
        definition.title,
        organization_id,
        definition.description,
        definition.agent_type,
        definition.schedule_type,
        definition.interval_seconds,
        definition.cron_expression,
        next_run_at,
        prompt,
        user_id,
        user_id,
        definition.key,
        json.dumps(trigger_config),
        json.dumps(request_template),
        json.dumps(actions),
        "Review the generated request and recorded task outputs before approval.",
    )


async def _insert_builtin_workflow_row(conn: Any, values: tuple[Any, ...]) -> Any:
    """Insert one copy; return its id, or None if the constraint won the race.

    Split out as a module-level function so the failure-injection test can
    replace it without touching transaction or locking logic.
    """
    row = await conn.fetchrow(_INSERT_SQL, *values)
    return row["id"] if row is not None else None


# Rewrite ONLY the three catalog-owned columns. Identity (id, builtin_key,
# organization_id, user_id, created_by, is_system), cadence (schedule_type,
# interval_seconds, cron_expression, trigger_config, next_run_at), run history
# (run_count, last_run_at) and timestamps are deliberately absent from SET.
# The IS DISTINCT FROM predicate makes a repeated refresh a no-op: no UPDATE
# fires, so updated_at stays put too.
_REFRESH_SQL = """
    UPDATE schedules
    SET actions = ($4::text)::jsonb,
        request_template = ($5::text)::jsonb,
        prompt = $6
    WHERE organization_id = $1::uuid
      AND user_id = $2::uuid
      AND is_system = true
      AND builtin_key = $3
      AND (actions IS DISTINCT FROM ($4::text)::jsonb
           OR request_template IS DISTINCT FROM ($5::text)::jsonb
           OR prompt IS DISTINCT FROM $6)
    RETURNING id
"""


async def _refresh_builtin_workflow_row(
    conn: Any,
    organization_id: str,
    user_id: str,
    key: str,
    values: dict[str, str],
) -> bool:
    """Upgrade one existing row in place; True when it actually changed.

    Split out so the backfill and the seeding service share exactly one
    implementation of "make this row match the catalog".
    """
    row = await conn.fetchrow(
        _REFRESH_SQL,
        organization_id,
        user_id,
        key,
        values["actions"],
        values["request_template"],
        values["prompt"],
    )
    return row is not None


async def _seed_on_connection(
    conn: Any,
    organization_id: UUID | str,
    user_id: UUID | str,
    *,
    refresh_actions: bool = False,
) -> dict[str, int]:
    """Seed one user's copies using an existing, already-transacted connection.

    With ``refresh_actions``, every already-present copy is additionally
    upgraded to the current catalog definition (``actions``,
    ``request_template``, ``prompt``) in place.
    """
    org = str(organization_id)
    uid = str(user_id)

    # Transaction-scoped advisory lock keyed on the tenant+user pair. Concurrent
    # calls for the same user serialise here; the lock releases with the
    # transaction, including on error. ON CONFLICT DO NOTHING is the second,
    # constraint-backed layer for any writer that bypasses this lock.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"builtin_workflows:{org}:{uid}",
    )

    definitions = builtin_workflow_definitions(org)
    keys = [d.key for d in definitions]

    existing_rows = await conn.fetch(
        """
        SELECT builtin_key
        FROM schedules
        WHERE organization_id = $1::uuid
          AND user_id = $2::uuid
          AND is_system = true
          AND builtin_key = ANY($3::text[])
        """,
        org,
        uid,
        keys,
    )
    present = {row["builtin_key"] for row in existing_rows}

    # A timestamp is only ever minted for a row that is actually inserted. A
    # no-op repeat call therefore leaves created_at/updated_at/next_run_at
    # exactly as they were.
    now = datetime.now(timezone.utc)
    sync_values = catalog_sync_values(org) if refresh_actions else {}
    created = 0
    refreshed = 0
    for definition in definitions:
        if definition.key in present:
            if refresh_actions and await _refresh_builtin_workflow_row(
                conn, org, uid, definition.key, sync_values[definition.key]
            ):
                refreshed += 1
            continue
        inserted_id = await _insert_builtin_workflow_row(
            conn, _row_values(definition, org, uid, now)
        )
        if inserted_id is not None:
            created += 1

    existing = len(definitions) - created
    if created:
        logger.info(
            "Seeded %d built-in workflow(s) for user %s in org %s",
            created,
            uid,
            org,
        )
    if refreshed:
        logger.info(
            "Refreshed %d built-in workflow(s) for user %s in org %s",
            refreshed,
            uid,
            org,
        )
    return {
        "created": created,
        "refreshed": refreshed,
        "existing": existing,
        "total": len(definitions),
    }


async def ensure_builtin_workflows(
    organization_id: UUID | str,
    user_id: UUID | str,
    *,
    pool: Any | None = None,
    conn: Any | None = None,
    refresh_actions: bool = False,
) -> dict[str, int]:
    """Guarantee a user owns exactly one copy of every built-in workflow.

    Idempotent and concurrency-safe. The whole seed runs in one transaction:

    * ``conn`` — seed on the caller's connection, inside the caller's existing
      transaction. The caller MUST already have a transaction open (as
      ``UserRepository.create`` does); this function does not open one, so the
      advisory lock and the inserts share that transaction's atomicity. User
      creation uses this so a seeding failure rolls the user row back too: a
      user is never left half-created and silently unseeded.
    * ``pool`` — seed in a fresh transaction on an explicit pool (tests).
    * neither — seed in a fresh transaction on the process pool.

    Returns ``{"created": n, "refreshed": r, "existing": m, "total": n + m}``.
    ``refresh_actions`` defaults to ``False``: callers get the durable
    insert-only contract unless they explicitly ask for the catalog upgrade.
    """
    if not organization_id or not user_id:
        raise ValueError(
            "ensure_builtin_workflows() requires both organization_id and "
            "user_id; refusing to seed an unscoped built-in workflow."
        )

    if conn is not None:
        return await _seed_on_connection(
            conn,
            organization_id,
            user_id,
            refresh_actions=refresh_actions,
        )

    if pool is not None:
        async with scoped_acquire_on(
            pool,
            user_id=user_id,
            organization_id=organization_id,
        ) as acquired:
            async with acquired.transaction():
                return await _seed_on_connection(
                    acquired,
                    organization_id,
                    user_id,
                    refresh_actions=refresh_actions,
                )

    async with scoped_acquire(
        user_id=user_id,
        organization_id=organization_id,
    ) as acquired:
        async with acquired.transaction():
            return await _seed_on_connection(
                acquired,
                organization_id,
                user_id,
                refresh_actions=refresh_actions,
            )


async def ensure_builtin_workflows_for_org(
    organization_id: UUID | str,
    *,
    pool: Any | None = None,
    refresh_actions: bool = False,
) -> dict[str, int]:
    """Seed every active human user in an organization.

    Provided for the backfill task so it reuses this service instead of writing
    a second implementation. Skips every daemon identity — the
    ``daemon-service:*`` account and any other ``role='daemon'`` user such as a
    remote-engine agent — because a daemon is infrastructure rather than a
    person and must not collect a human's per-user built-in copies.

    ``refresh_actions`` upgrades each user's existing copies to the current
    catalog definition; it is off by default so boot-time seeding never
    rewrites live rows.
    """
    org = str(organization_id)
    if pool is None:
        async with scoped_acquire(
            organization_id=org, role="system"
        ) as conn:
            user_ids = await _active_human_user_ids(conn, org)
    else:
        async with scoped_acquire_on(
            pool, organization_id=org, role="system"
        ) as conn:
            user_ids = await _active_human_user_ids(conn, org)

    totals = {"created": 0, "refreshed": 0, "existing": 0, "users": 0}
    for user_id in user_ids:
        result = await ensure_builtin_workflows(
            org,
            user_id,
            pool=pool,
            refresh_actions=refresh_actions,
        )
        totals["created"] += result["created"]
        totals["refreshed"] += result["refreshed"]
        totals["existing"] += result["existing"]
        totals["users"] += 1
    return totals


async def _active_human_user_ids(conn: Any, organization_id: str) -> list[str]:
    # A daemon identity is never a human owner: the role excludes every daemon
    # account (including remote-engine identities such as
    # ``remote-agent+<target>@lucent.local``), and the external_id prefix keeps
    # older ``daemon-service:*`` rows out even if their role ever drifts.
    rows = await conn.fetch(
        """
        SELECT id
        FROM users
        WHERE organization_id = $1::uuid
          AND is_active = true
          AND role <> 'daemon'
          AND COALESCE(external_id, '') NOT LIKE 'daemon-service:%'
        ORDER BY created_at
        """,
        organization_id,
    )
    return [str(row["id"]) for row in rows]
