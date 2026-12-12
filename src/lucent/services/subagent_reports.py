"""Push background task and request results into the conversation that caused them.

A chat session that delegates work becomes a supervisor: the person expects it to
follow through when a task finishes or a request reaches a decision point,
without having to ask or reload. Three things make that real:

* **Signal** — migration 145 publishes content-free ``lucent_subagent_report``
  notifications. This service consumes them on its own LISTEN connection.
* **Card** — a durable, visible ``subagent_report`` event is appended to the
  session transcript, so the report survives reload and reads as part of the
  conversation rather than as transient UI chrome.
* **Turn** — the outcome is enqueued on the session's inbox, which the chat turn
  executor drains. A conversation in an autonomous mode continues immediately,
  with its normal tool surface, so it can act on what it just learned instead of
  only describing it. Any other mode leaves the row pending until the person
  speaks, which is the same queue and the same turn builder either way — there
  is no separate "reporting" turn.

Everything is best-effort by design: a report that cannot be produced must
never break chat, and a failed enqueue must never lose the card.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
import json
import os
from typing import Any
from uuid import UUID

import asyncpg

from lucent.constants import (
    INTERRUPTIBLE_TASK_STATUSES,
    TERMINAL_TASK_STATUSES,
)
from lucent.db.llm_sessions import LLMSessionRepository
from lucent.db.pool import scoped_acquire
from lucent.db.requests import RequestRepository
from lucent.logging import get_logger
from lucent.services.delegated_work import (
    is_blocked_request,
    request_status_label,
    summarize_report_event,
    task_status_label,
)

logger = get_logger(__name__)

REPORT_CHANNEL = "lucent_subagent_report"
REPORT_EVENT_TYPE = "subagent_report"

# Coalesce a burst of transitions (a task finishing usually moves its request
# too) into a single report rather than a card per row.
DEBOUNCE_SECONDS = float(os.environ.get("LUCENT_SUBAGENT_REPORT_DEBOUNCE_SECONDS", "8"))
_MAX_REPORT_TEXT = 4000

# ``pg_notify`` is fire-and-forget: a transition that lands while this process
# is restarting, or while the LISTEN connection is re-establishing, produces no
# callback and no retry — the outcome simply never reaches the conversation.
# Observed live: a request escalated out of its review budget and left a chat
# with zero report rows for it, while the row sat stranded for days. A periodic
# sweep re-derives "which settled outcomes has this conversation never been
# told about" from durable state, so a dropped notification costs latency
# instead of the report.
SWEEP_INTERVAL_SECONDS = float(
    os.environ.get("LUCENT_SUBAGENT_REPORT_SWEEP_SECONDS", "300")
)
# Bound one sweep so a large backlog cannot hold the loop for minutes.
SWEEP_BATCH_LIMIT = int(os.environ.get("LUCENT_SUBAGENT_REPORT_SWEEP_LIMIT", "50"))
# How far back the catch-up looks. A deploy must not resurrect every historical
# outcome into threads that moved on long ago; this window matches the inbox
# retention window so a recovered report is still one the person would be
# answered about.
SWEEP_CATCHUP_HOURS = float(
    os.environ.get("LUCENT_SUBAGENT_REPORT_CATCHUP_HOURS", "48")
)
# A request in one of these states is a settled outcome the conversation is owed.
_REPORTABLE_REQUEST_STATUSES = (
    "review",
    "needs_rework",
    "completed",
    "failed",
    "cancelled",
)

# Agent-facing guidance appended to a failure/rework/stall report. It rides in
# the report's own prompt (never in the card body, which renders verbatim to the
# person) and tells the continuing turn what it now owns.
_CORRECTION_DIRECTIVE = (
    "This work did not land. Diagnose it before you describe it: the cause is in "
    "the report above, not in the fact that it stopped. Then correct what you "
    "can yourself — reopen or retry the failed task with the failure text as "
    "guidance, add the missing step, or re-scope the plan. Only hand it to the "
    "person when the fix needs something you cannot reach (a credential, a "
    "machine, a decision that is genuinely theirs), and say plainly what that is."
)


def _is_terminal_request_status(status: str | None) -> bool:
    """Whether a request status is a final outcome worth a reply.

    ``review`` is deliberately excluded: it is Lucent's own post-completion
    quality gate, which runs automatically and resolves within seconds. It is an
    internal step, not a decision the person makes, so answering it produces a
    reply that describes work as unfinished moments before it completes.
    """
    return str(status or "") in {"completed", "failed", "cancelled"}


def _is_blocked_request(request: dict[str, Any]) -> bool:
    """Whether a request is stuck with no automatic path forward.

    The distinction matters beyond wording: an ordinary milestone rides the
    reply interval, but a request that will never advance on its own is exactly
    the case where the person (and the supervising agent) must be told, so it
    bypasses every suppression that is merely a cost control.

    Delegates to the digest's rule so the card and the next turn's delegated-work
    block can never disagree about the same request.
    """
    return is_blocked_request(request)


def _is_self_correctable(signal_kind: str, request: dict[str, Any]) -> bool:
    """Whether the failure still has an automatic retry path.

    A failed *task* is always retryable — ``retry_task`` accepts ``failed`` — so a
    request stopped on one is fixable by retrying it with the failure as
    guidance. Only a spent rework budget is a genuine dead end, and only
    ``cancelled`` is a deliberate decision nobody should silently undo. The
    report text must not promise a retry that will not happen, nor tell the
    person to act on something the agent could simply retry itself.

    Budget exhaustion can leave the request in either ``needs_rework`` *or*
    ``review`` — the escalation deliberately parks it in ``review`` so a person
    sees it. Both are dead ends once the budget is spent, so the budget check has
    to come first rather than being reached only via ``needs_rework``.
    """
    if _is_blocked_request(request):
        return False
    status = (request or {}).get("status")
    if signal_kind.startswith("request."):
        status = signal_kind.split(".", 1)[1]
    return status not in {"cancelled"}


def _as_uuid(value: Any) -> UUID | None:
    if not value:
        return None
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError):
        return None


def _clip(text: str | None, limit: int) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


class SubagentReportService:
    """Consume delegated-work notifications and report them into their session."""

    def __init__(self) -> None:
        self._connection: asyncpg.Connection | None = None
        self._task: asyncio.Task | None = None
        self._database_url: str | None = None
        self._pending: dict[str, dict[str, Any]] = {}
        self._session_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._debounce_task: asyncio.Task | None = None
        self._sweep_task: asyncio.Task | None = None
        self._shutdown = asyncio.Event()

    # -- lifecycle -----------------------------------------------------

    async def start(self, database_url: str | None = None) -> None:
        """Attach the LISTEN connection and start the consumer loop."""
        if self._task and not self._task.done():
            return
        self._database_url = database_url or os.environ.get("DATABASE_URL")
        if not self._database_url:
            logger.info("Subagent reports disabled: no database URL")
            return
        self._shutdown.clear()
        self._task = asyncio.create_task(self._run(), name="subagent-reports")
        self._sweep_task = asyncio.create_task(
            self._run_sweep(), name="subagent-reports-sweep"
        )

    async def stop(self) -> None:
        """Detach the listener and let the consumer finish."""
        self._shutdown.set()
        for task in (self._debounce_task, self._sweep_task):
            if task and not task.done():
                task.cancel()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self._sweep_task and not self._sweep_task.done():
            try:
                await self._sweep_task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self._sweep_task = None
        connection, self._connection = self._connection, None
        if connection and not connection.is_closed():
            try:
                await connection.remove_listener(REPORT_CHANNEL, self._on_notification)
                await connection.close()
            except Exception:
                logger.debug("Failed to close report listener", exc_info=True)

    # -- listener ------------------------------------------------------

    async def _run(self) -> None:
        while not self._shutdown.is_set():
            try:
                await self._connect()
                # The LISTEN connection delivers callbacks; idle here until
                # shutdown so the task stays alive without polling.
                await self._shutdown.wait()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Subagent report listener failed; retrying", exc_info=True)
                await asyncio.sleep(15)

    async def _connect(self) -> None:
        connection = await asyncpg.connect(self._database_url)
        await connection.add_listener(REPORT_CHANNEL, self._on_notification)
        self._connection = connection
        logger.info("Subagent report listener connected on %s", REPORT_CHANNEL)

    @staticmethod
    def _pending_key(signal: dict[str, Any]) -> str:
        """Coalescing key for one pending outcome.

        Keyed on *outcome*, not session: a task finishing usually moves its
        request too, and those are two distinct reports a person wants to see.
        Keying on the session alone silently dropped one of them.
        """
        return (
            f"{signal['session_id']}:{signal['request_id']}:"
            f"{signal.get('task_id') or ''}:{signal.get('kind', '')}"
        )

    def _on_notification(self, _conn, _pid, _channel, payload: str) -> None:
        """Queue a report signal (sync callback — must not block)."""
        try:
            event = json.loads(payload)
            session_id = str(event["session_id"])
            request_id = str(event["request_id"])
        except (TypeError, ValueError, KeyError):
            logger.warning("Ignoring malformed subagent report payload")
            return
        org_id = str(event.get("organization_id") or "")
        if not org_id:
            return
        task_id = event.get("task_id")
        kind = str(event.get("kind") or "")
        signal = {
            "session_id": session_id,
            "request_id": request_id,
            "task_id": str(task_id) if task_id else None,
            "kind": kind,
            "organization_id": org_id,
            "user_id": str(event["user_id"]) if event.get("user_id") else None,
        }
        self._pending[self._pending_key(signal)] = signal
        if self._debounce_task is None or self._debounce_task.done():
            self._debounce_task = asyncio.create_task(
                self._flush_after_debounce(), name="subagent-reports-flush"
            )

    async def _flush_after_debounce(self) -> None:
        try:
            await asyncio.sleep(DEBOUNCE_SECONDS)
        except asyncio.CancelledError:
            return
        pending, self._pending = self._pending, {}

        # A finished task almost always moves its request in the same instant.
        # Reporting both would stack two cards (and two replies) that say the
        # same thing, so one burst becomes one report: the request-level outcome
        # is the headline and the task detail rides along in the body.
        by_session: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for signal in pending.values():
            by_session[signal["session_id"]].append(signal)

        for session_id, signals in by_session.items():
            try:
                await self._handle_batch(signals)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Subagent report handling failed for session %s; re-queuing",
                    session_id,
                    exc_info=True,
                )
                # Put the burst back so it is retried instead of lost. A failure
                # here is usually transient (a database blip, a lock timeout), and
                # the card this would have produced is the only record the person
                # gets — dropping it silently is the worst possible outcome.
                for signal in signals:
                    key = self._pending_key(signal)
                    self._pending.setdefault(key, signal)

        # Handling a burst can take a while (it generates a reply turn), and new
        # signals that arrive meanwhile land in the fresh _pending dict without
        # being able to schedule their own flush — this task is still running, so
        # _on_notification's "is the flush done?" check says no. Without this
        # re-arm, anything that arrives mid-flush sits unflushed indefinitely.
        if self._pending and not self._shutdown.is_set():
            self._debounce_task = asyncio.create_task(
                self._flush_after_debounce(), name="subagent-reports-flush"
            )

    # -- durable catch-up ----------------------------------------------

    async def _run_sweep(self) -> None:
        """Periodically re-derive reports that no notification ever delivered.

        ``pg_notify`` is best-effort by design: it delivers to sessions that are
        listening *at that moment*. A transition that lands during a process
        restart, a deploy, or a dropped LISTEN connection produces no callback
        and nothing retries it — the outcome is durable in `requests`/`tasks` and
        completely invisible in the conversation that caused it. Observed live:
        a request exhausted its rework budget and escalated, and the originating
        chat had zero report rows for it days later.

        The sweep closes that hole by asking durable state, not memory: for every
        chat that delegated work, which requests have settled into a reportable
        outcome and have no card representing that outcome yet. It is idempotent
        by construction — `upsert_report_card` de-duplicates on the burst
        identity — so a sweep that races a live notification costs one no-op
        write, never a duplicate message.
        """
        # Let startup settle (migrations, pool warm-up) before the first pass.
        try:
            await asyncio.sleep(min(SWEEP_INTERVAL_SECONDS, 30))
        except asyncio.CancelledError:
            return
        while not self._shutdown.is_set():
            try:
                repaired = await self._sweep_once()
                if repaired:
                    logger.info(
                        "Subagent report sweep delivered %d missed outcome(s)",
                        repaired,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Subagent report sweep failed; will retry", exc_info=True)
            try:
                await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                return

    async def _sweep_once(self) -> int:
        """One catch-up pass. Returns how many outcomes were reported."""
        repaired = 0
        async with scoped_acquire(role="system") as conn:
            rows = await conn.fetch(
                """SELECT r.id::text AS request_id,
                          r.organization_id::text AS organization_id,
                          r.status AS status,
                          s.id::text AS session_id,
                          s.user_id::text AS user_id,
                          latest.raw_kind
                     FROM requests r
                     JOIN llm_sessions s
                       ON s.organization_id = r.organization_id
                      AND s.kind = 'chat'
                      AND s.status NOT IN ('archived', 'deleted')
                      AND (
                          s.id = r.origin_session_id
                          OR s.id IN (
                              SELECT lsr.session_id
                                FROM llm_session_requests lsr
                               WHERE lsr.request_id = r.id
                                 AND lsr.relation = 'created'
                          )
                      )
                LEFT JOIN LATERAL (
                    SELECT e.raw->>'report_kind' AS raw_kind
                      FROM llm_session_events e
                     WHERE e.session_id = s.id
                       AND e.event_type = 'subagent_report'
                       AND e.raw->>'request_id' = r.id::text
                     ORDER BY e.sequence DESC
                     LIMIT 1
                ) latest ON TRUE
                    WHERE r.status = ANY($1::text[])
                      -- "Reported" means *this request status* was reported, not
                      -- merely that some card exists: a card written for a task
                      -- outcome does not tell the conversation where the request
                      -- itself ended up. `IS DISTINCT FROM` covers the no-card
                      -- case too, since `raw_kind` is then NULL.
                      AND latest.raw_kind IS DISTINCT FROM ('request.' || r.status)
                      -- Bound the catch-up. Matching the reply-age cutoff means
                      -- anything the sweep recovers is still something the person
                      -- would actually be answered about, rather than a
                      -- months-old outcome surfaced out of nowhere. The exception
                      -- is a blocked request: a spent rework budget never resolves
                      -- itself, so it stays a standing obligation however old it
                      -- is — that is precisely the state that went unreported for
                      -- days while its thread showed nothing.
                      AND (
                          r.updated_at > NOW() - make_interval(hours => $3)
                          OR (
                              r.status IN ('review', 'needs_rework')
                              AND r.max_reviews > 0
                              AND r.review_count >= r.max_reviews
                          )
                      )
                 ORDER BY r.updated_at DESC
                    LIMIT $2""",
                list(_REPORTABLE_REQUEST_STATUSES),
                SWEEP_BATCH_LIMIT,
                SWEEP_CATCHUP_HOURS,
            )
            for row in rows:
                signal = {
                    "session_id": row["session_id"],
                    "request_id": row["request_id"],
                    "task_id": None,
                    "kind": f"request.{row['status']}",
                    "organization_id": row["organization_id"],
                    "user_id": row["user_id"],
                }
                # Suppressed reports are re-checked here forever, so the sweep
                # must never re-notify something it already reported. The card's
                # own de-duplication is the backstop, but skipping the work
                # entirely keeps a quiet sweep cheap.
                key = self._pending_key(signal)
                if key in self._pending:
                    continue
                try:
                    await self._handle_one(signal)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "Sweep could not report request %s to session %s",
                        row["request_id"],
                        row["session_id"],
                        exc_info=True,
                    )
                    continue
                repaired += 1
        return repaired

    @staticmethod
    def _signal_identity(signal: dict[str, Any]) -> str:
        """A stable identity for one contributing notification.

        Every notification is already unique: migration 145's trigger publishes
        exactly one signal per (session, request, task, status transition), and
        the debounce key in ``_on_notification`` keeps at most one of each per
        burst. Replaying the same transition (a trigger re-fire after a
        reconnect) yields the same identity, which is what makes de-duplication
        still work.
        """
        return f"{signal.get('kind', '')}:{signal.get('task_id') or ''}"

    @staticmethod
    def _state_fingerprint(signal: dict[str, Any], context: dict[str, Any]) -> str:
        """Observable state as-of this burst, for signals with no task id.

        Request-level notifications carry no per-event id, so ``kind`` alone
        cannot distinguish a second ``request.review`` (after a rework cycle)
        from a replay of the first. The re-read state can: a genuine replay
        lands on the same rows and produces the same fingerprint, while a later
        transition that changed the request's contents produces a different one.
        """
        counts = context.get("counts") or {}
        request = context.get("request") or {}
        parts = [
            str(request.get("status") or ""),
            str(counts.get("total") or 0),
            str(counts.get("completed") or 0),
            str(counts.get("failed") or 0),
            str(counts.get("running") or 0),
            str(counts.get("queued") or 0),
            # A request can settle into a *different* quality verdict at the same
            # status and task counts — e.g. `needs_rework` from a fixable defect
            # versus `needs_rework` with the budget now spent. Including the
            # budget keeps the sweep from treating that second, materially
            # different state as a replay of the first card.
            str(request.get("review_count") or 0),
            str(request.get("max_reviews") or 0),
        ]
        return ":".join(parts)

    @classmethod
    def _burst_identity(
        cls,
        signals: list[dict[str, Any]],
        context: dict[str, Any] | None = None,
    ) -> str:
        """Identity of a whole burst — the *set of events*, not of kinds.

        This used to hash only the sorted set of kinds, so two genuinely
        distinct bursts that happened to share a kind set (e.g. two separate
        ``task.completed`` bursts on the same request) produced the same key and
        the second one was silently dropped. Including each signal's own
        identity means a burst can only collide with a replay of itself.
        """
        parts = [cls._signal_identity(s) for s in signals]
        if context is not None:
            for signal in signals:
                if not signal.get("task_id"):
                    parts.append(
                        f"{signal.get('kind', '')}#"
                        f"{cls._state_fingerprint(signal, context)}"
                    )
        return "|".join(sorted(parts))

    # -- reporting -----------------------------------------------------

    @staticmethod
    def _rank(signal: dict[str, Any]) -> int:
        """Higher wins when collapsing a burst into one report.

        Ordered by how final the outcome is, NOT by how urgent it feels.
        ``cancelled`` must outrank ``review``: a burst carrying both means the
        request was reviewed and then cancelled (or vice versa) in one window,
        and the surviving card must describe where it actually ended up. Ranking
        ``review`` above ``cancelled`` produced a card that said "checking the
        finished work" for a cancelled request — a contradiction the reader
        cannot resolve.
        """
        rank = {
            "request.completed": 100,
            "request.failed": 97,
            "request.cancelled": 95,
            "request.needs_rework": 90,
            "request.review": 85,
            "task.needs_review": 60,
            "task.failed": 57,
            "task.cancelled": 55,
            "task.completed": 50,
        }
        return rank.get(signal.get("kind", ""), 0)

    async def _handle_batch(self, signals: list[dict[str, Any]]) -> None:
        if not signals:
            return
        signals = sorted(signals, key=self._rank, reverse=True)
        primary = signals[0]
        request_ids = {s["request_id"] for s in signals}
        if len(request_ids) > 1:
            # Distinct requests in one burst: report them separately so neither
            # is swallowed. Bounded because a burst is one debounce window.
            for signal in signals:
                await self._handle_one(signal)
            return
        async with self._session_locks[primary["session_id"]]:
            context = await self._load_context(primary)
            if not context:
                return
            card = self._build_card(primary, context)
            extras = [
                self._event_phrase(s)
                for s in signals[1:]
                if self._adds_information(primary, s)
            ]
            if extras:
                card["body"] = " ".join(
                    part
                    for part in [card["body"], "Also: " + "; ".join(extras) + "."]
                    if part
                )
            # The dedupe key covers the whole burst, so a replayed notification
            # cannot produce a duplicate card — while a *different* burst that
            # happens to carry the same kinds still gets its own card.
            card["dedupe_key"] = (
                f"{primary['request_id']}:"
                f"{self._burst_identity(signals, context)}"
            )
            event_row = await self._write_card(primary, card, context)
            if event_row is None:
                # The card already reflects this outcome; the work is unchanged
                # so there is nothing new for the model to act on.
                return
            await self._enqueue_report_turn(primary, card, context)

    @staticmethod
    def _adds_information(primary: dict[str, Any], other: dict[str, Any]) -> bool:
        """Whether a secondary event tells the person anything new.

        A request reaching a terminal state subsumes every task event in that
        same burst — "the request is complete" already implies its tasks
        finished, and listing them again reads as noise.
        """
        primary_kind = str(primary.get("kind", ""))
        other_kind = str(other.get("kind", ""))
        if not other_kind or other_kind == primary_kind:
            return False
        if primary_kind.startswith("request."):
            return False
        # A task-level headline does benefit from mentioning that the request as
        # a whole also moved, as long as that is a different fact.
        return other_kind.startswith("request.")

    @staticmethod
    def _event_phrase(signal: dict[str, Any]) -> str:
        kind = signal.get("kind", "")
        status = kind.split(".", 1)[1] if "." in kind else kind
        if kind.startswith("request."):
            return f"request {request_status_label(status)}"
        return f"task {task_status_label(status)}"

    async def _handle_one(self, signal: dict[str, Any]) -> None:
        async with self._session_locks[signal["session_id"]]:
            context = await self._load_context(signal)
            if not context:
                return
            card = self._build_card(signal, context)
            card["dedupe_key"] = (
                f"{signal['request_id']}:"
                f"{self._burst_identity([signal], context)}"
            )
            event_row = await self._write_card(signal, card, context)
            if event_row is None:
                return
            await self._enqueue_report_turn(signal, card, context)

    async def _load_context(self, signal: dict[str, Any]) -> dict[str, Any] | None:
        """Re-read the real state. The notification payload is never trusted.

        Returns ``None`` only when the session genuinely no longer exists, or the
        conversation opted out of reports — both permanent, intentional no-report
        cases. Transient database failures RAISE instead: returning ``None`` for
        them used to drop the report entirely, so a momentary hiccup lost a card
        that nothing would ever regenerate.
        """
        org_id = signal["organization_id"]
        repo = RequestRepository(await _get_pool())
        try:
            async with scoped_acquire(organization_id=org_id) as conn:
                session_row = await conn.fetchrow(
                    """SELECT id::text AS id, kind, status, user_id::text AS user_id,
                              model, agent_definition_id::text AS agent_definition_id,
                              metadata, last_message_at
                       FROM llm_sessions
                       WHERE id = $1::uuid AND organization_id = $2::uuid""",
                    _as_uuid(signal["session_id"]),
                    _as_uuid(org_id),
                )
                if not session_row:
                    logger.info(
                        "Subagent report for session %s: session no longer exists",
                        signal["session_id"],
                    )
                    return None
                request_row = await conn.fetchrow(
                    """SELECT id::text AS id, title, status, created_by::text AS created_by,
                              review_count, max_reviews, review_feedback
                       FROM requests
                       WHERE id = $1::uuid AND organization_id = $2::uuid""",
                    _as_uuid(signal["request_id"]),
                    _as_uuid(org_id),
                )
                task_row = None
                if signal.get("task_id"):
                    task_row = await conn.fetchrow(
                        """SELECT id::text AS id, title, status, agent_type,
                                  error, result_summary,
                                  -- Prefer the actual output. A remote executor
                                  -- reports a terse result_summary ("Completed on
                                  -- remote X in 0.3s") that would otherwise mask
                                  -- the host output the person asked for.
                                  left(COALESCE(NULLIF(result, ''), result_summary, ''), 4000) AS result_excerpt,
                                  cancel_requested_at
                           FROM tasks
                           WHERE id = $1::uuid AND organization_id = $2::uuid""",
                        _as_uuid(signal["task_id"]),
                        _as_uuid(org_id),
                    )
                counts = await conn.fetchrow(
                    """SELECT count(*) FILTER (WHERE status IN ('claimed','running')) AS running,
                              count(*) FILTER (WHERE status = 'completed') AS completed,
                              count(*) FILTER (WHERE status = 'failed') AS failed,
                              count(*) FILTER (WHERE status IN ('pending','planned')) AS queued,
                              count(*) AS total
                       FROM tasks
                       WHERE request_id = $1::uuid
                         AND title <> 'Post-completion review'""",
                    _as_uuid(signal["request_id"]),
                )
                # A request-level report is the headline, but the person wants to
                # know what the work actually produced. Without this the reply
                # turn has nothing concrete to say and degrades into a status
                # sentence. Bounded so a large request cannot flood the prompt.
                #
                # `status` and `id` ride along so the card can name the failure
                # itself: an unqualified "a task failed" leaves the reply turn
                # with nothing to diagnose, and the person with nothing to act on.
                result_rows = await conn.fetch(
                    """SELECT id::text AS id, title, status, error,
                              left(COALESCE(NULLIF(result, ''), result_summary, ''), 2000) AS result_excerpt
                       FROM tasks
                       WHERE request_id = $1::uuid
                         AND title <> 'Post-completion review'
                         AND status IN ('completed', 'failed', 'needs_review')
                       ORDER BY sequence_order, created_at
                       LIMIT 5""",
                    _as_uuid(signal["request_id"]),
                )
                # The most recent review task's verdict is the only record of WHY
                # work was sent back. Without it a rework report can say "sent back"
                # and nothing more, so neither the person nor the supervising agent
                # can tell a fixable defect from an exhausted budget.
                review_row = await conn.fetchrow(
                    """SELECT id::text AS id, status, error,
                              left(COALESCE(result, result_summary, ''), 3000) AS review_excerpt
                       FROM tasks
                       WHERE request_id = $1::uuid
                         AND (agent_type = 'request-review'
                              OR title = 'Post-completion review')
                       ORDER BY COALESCE(completed_at, updated_at) DESC
                       LIMIT 1""",
                    _as_uuid(signal["request_id"]),
                )
        except Exception:
            # Transient failure: let it propagate so the flush's per-session
            # guard retries the burst. Swallowing it here turned a momentary
            # database hiccup into a permanently lost report.
            logger.warning(
                "Failed to load report context for session %s; will retry",
                signal["session_id"],
                exc_info=True,
            )
            raise

        metadata = session_row["metadata"] if isinstance(session_row["metadata"], dict) else {}
        if metadata.get("subagent_reports_disabled"):
            logger.info(
                "Subagent report for session %s: reports disabled for this conversation",
                signal["session_id"],
            )
            return None
        return {
            "session": dict(session_row),
            "request": dict(request_row) if request_row else None,
            "task": dict(task_row) if task_row else None,
            "counts": dict(counts) if counts else {},
            "task_results": [dict(r) for r in result_rows],
            "review": dict(review_row) if review_row else None,
            "repo": repo,
        }

    def _build_card(
        self, signal: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        request = context.get("request") or {}
        task = context.get("task") or {}
        counts = context.get("counts") or {}
        kind = signal["kind"]

        # The card describes the request's state as RE-READ, not as the signal
        # claimed. A burst can carry several transitions, and the signal that won
        # the ranking is not always the one that decided the final status — a
        # card whose headline says "review" while its own request block says
        # "cancelled" is unresolvable for the reader.
        authoritative_status = (
            str(request.get("status") or "") if kind.startswith("request.") else ""
        )
        headline_kind = (
            f"request.{authoritative_status}"
            if authoritative_status and not kind.startswith("task.")
            else kind
        )
        if headline_kind != kind:
            logger.info(
                "Report card headline follows the re-read status (%s) rather "
                "than the signal (%s) for request %s",
                headline_kind,
                kind,
                signal.get("request_id"),
            )

        headline = summarize_report_event(
            kind=headline_kind, request=request, task=task
        )
        blocked = _is_blocked_request(request) and not kind.startswith("task.")
        if blocked:
            # `review` is Lucent's automatic post-completion check, which normally
            # resolves on its own. A request sitting there with a spent rework
            # budget is the opposite: nothing will ever move it. Reporting the
            # generic "checking the finished work automatically" headline for that
            # state told the reader to wait for something that was never coming.
            headline = (
                "Blocked: this request used its whole rework budget and needs "
                "your decision."
            )
        details: list[str] = []
        if kind.startswith("task."):
            status = kind.split(".", 1)[1]
            if status in TERMINAL_TASK_STATUSES or status == "needs_review":
                excerpt = _clip(
                    task.get("result_excerpt") or task.get("error"), _MAX_REPORT_TEXT
                )
                if excerpt:
                    details.append(excerpt)
            if task.get("cancel_requested_at") and status in INTERRUPTIBLE_TASK_STATUSES:
                details.append("Stopping as requested.")
        else:
            # A request-level report is the headline, but the person still wants
            # to know what the work actually produced. Otherwise the reply turn
            # has nothing concrete to say and degrades into a status sentence.
            # NOTE: the result excerpts are appended BEFORE the status sentence
            # so a 1200-char reply prompt cannot truncate the result away and
            # leave only "the work is ready" — which produced replies that
            # correctly complained the report was empty.
            for result in context.get("task_results") or []:
                title = _clip(result.get("title"), 90)
                excerpt = _clip(
                    result.get("result_excerpt") or result.get("error"), 400
                )
                if excerpt:
                    details.append(f'"{title}": {excerpt}')
            # A failure with no stated cause is not actionable: the reply turn
            # cannot diagnose it and the person cannot judge whether it is theirs
            # to fix. Every failed task's error is quoted explicitly, because a
            # failed request could otherwise show only its *successful* siblings.
            #
            # The error is only added when the result excerpt above did not
            # already carry it (a failed task usually has no `result`, so the
            # excerpt IS the error) — otherwise the same sentence appeared twice.
            failed_tasks = [
                r
                for r in (context.get("task_results") or [])
                if str(r.get("status")) == "failed"
            ]
            for failed in failed_tasks:
                cause = _clip(failed.get("error"), 400)
                if not cause or cause in "\n".join(details):
                    continue
                details.append(
                    f'Cause — "{_clip(failed.get("title"), 90)}": {cause}'
                )
            review = context.get("review") or {}
            if headline_kind in {"request.needs_rework", "request.failed"}:
                feedback = _clip(
                    (request.get("review_feedback") or "").strip()
                    or review.get("review_excerpt"),
                    1200,
                )
                if feedback:
                    details.append(f"Review feedback: {feedback}")
            if blocked:
                details.append(
                    "This request has used its entire rework budget "
                    f"({int(request.get('review_count') or 0)} of "
                    f"{int(request.get('max_reviews') or 0)}) and has nothing "
                    "left that will run on its own. A person has to decide how "
                    "to proceed; do not describe it as still working."
                )
            elif headline_kind == "request.review":
                details.append(
                    "This is Lucent's automatic post-completion check; it is not "
                    "a human decision and it resolves on its own."
                )
            elif headline_kind == "request.needs_rework":
                details.append(
                    "The work is going back for another pass with the feedback "
                    "above."
                )
            elif headline_kind == "request.completed":
                details.append("All tasks finished and the result was approved.")
            elif headline_kind == "request.failed":
                details.append("The work stopped on a failed task.")
            elif headline_kind == "request.cancelled":
                details.append("The request was cancelled.")

        total = int(counts.get("total") or 0)
        if total:
            done = int(counts.get("completed") or 0)
            running = int(counts.get("running") or 0)
            summary = f"{done}/{total} tasks done"
            if running:
                summary += f", {running} running"
            details.append(summary + ".")

        status = headline_kind.split(".", 1)[1] if "." in headline_kind else ""
        attention = status in {"failed", "needs_rework"} or blocked
        # Agent-facing guidance is NOT card body. The card body renders verbatim
        # in the transcript, so "diagnose it before you describe it" would be
        # shown to the person as text about them. It travels as its own field,
        # used for the report turn's prompt and the persisted `raw`, and is
        # stripped before the card is rendered.
        guidance = ""
        if attention and _is_self_correctable(headline_kind, request):
            guidance = _CORRECTION_DIRECTIVE
        elif attention:
            guidance = (
                "This one is not self-correcting: the automatic path is spent. "
                "Say what blocked it, from the report above, and what the person "
                "can decide or unblock — do not offer to retry it yourself."
            )
        return {
            "kind": headline_kind,
            "severity": _severity_for(status),
            "headline": headline,
            "body": " ".join(part for part in details if part).strip(),
            "guidance": guidance,
            "blocked": blocked,
            "needs_attention": attention,
            "request": {
                "id": request.get("id"),
                "title": request.get("title"),
                "status": request.get("status"),
                "status_label": request_status_label(request.get("status")),
                "review_count": request.get("review_count"),
                "max_reviews": request.get("max_reviews"),
            },
            "task": (
                {
                    "id": task.get("id"),
                    "title": task.get("title"),
                    "status": task.get("status"),
                    "status_label": task_status_label(task.get("status")),
                }
                if task
                else None
            ),
            "url": f"/activity/{request.get('id')}" if request.get("id") else None,
        }

    async def _write_card(
        self,
        signal: dict[str, Any],
        card: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Create or refresh the one visible card for this request.

        Cards are a projection of a request's CURRENT state, not an audit trail:
        the same row is updated as the request advances. Appending a card per
        status change is what left the thread showing "READY FOR REVIEW" for work
        that had already completed, because nothing ever retracted the earlier
        card.

        ``None`` means exactly one thing: this exact card content is already
        stored (a replay of the same outcome). A failure to WRITE raises, because
        the caller treats ``None`` as "nothing to do" and would otherwise discard
        a report that was never stored.
        """
        session = context["session"]
        org_id = signal["organization_id"]
        repo = LLMSessionRepository(await _get_pool())
        # De-duplication is decided here, not by the caller: the burst identity
        # when one was supplied, and a stable request+kind identity otherwise, so
        # a direct call cannot accidentally store a second card for one outcome.
        key = _report_dedupe_key(signal, card)
        raw = {
            **card,
            "dedupe_key": key,
            "request_id": signal["request_id"],
            "report_kind": signal["kind"],
        }
        if signal.get("task_id"):
            raw["task_id"] = signal["task_id"]
        try:
            row, changed = await repo.upsert_report_card(
                session["id"],
                request_id=signal["request_id"],
                org_id=org_id,
                user_id=session.get("user_id"),
                detail=card["headline"],
                raw=raw,
            )
        except Exception:
            logger.warning(
                "Failed to persist subagent report card for session %s; retrying",
                session["id"],
                exc_info=True,
            )
            raise
        if not changed:
            logger.debug(
                "Subagent report for session %s: card for request %s already "
                "reflects this outcome",
                session["id"],
                signal["request_id"],
            )
            return None
        if row is None:
            return None
        if card.get("headline"):
            logger.info(
                "Subagent report card updated for session %s request %s: %s",
                session["id"],
                signal["request_id"],
                card["headline"],
            )
        return row

    async def _enqueue_report_turn(
        self,
        signal: dict[str, Any],
        card: dict[str, Any],
        context: dict[str, Any],
    ) -> None:
        """Queue this outcome as input; the executor decides when to continue.

        A report used to generate its own reply with tools disabled, which meant
        the agent could describe a failure but never correct it, and the reply
        could not be acted on until the person typed again. The completion is now
        an ordinary queue row: if the conversation is in an autonomous mode the
        executor runs the next turn immediately, with the full tool surface; if
        it is not, the row simply waits for the person's next message.

        The card is already durable, so a failure here loses nothing the person
        can see — it only delays the continuation.
        """
        session = context["session"]
        session_id = session["id"]
        org_id = signal["organization_id"]
        if str(session.get("kind") or "") != "chat":
            return
        if str(session.get("status") or "") in {"archived", "deleted"}:
            return

        from lucent.db.session_inbox import SessionInboxRepository

        try:
            await SessionInboxRepository(await _get_pool()).enqueue(
                session_id,
                organization_id=org_id,
                user_id=session.get("user_id"),
                kind="system",
                source="chat.subagent_report",
                content=_report_input_text(signal, card),
                metadata={
                    "surface": "chat",
                    "report_kind": signal["kind"],
                    "request_id": signal["request_id"],
                    "task_id": signal.get("task_id"),
                    "headline": card.get("headline") or "",
                    "guidance": card.get("guidance") or "",
                },
                # The burst identity is the same key the card de-duplicates on,
                # so the transcript and the continuation always agree: one card
                # per distinct outcome, and one turn per card.
                dedupe_key=_report_dedupe_key(signal, card),
            )
        except Exception:
            logger.warning(
                "Could not queue the report turn for session %s; card is durable",
                session_id,
                exc_info=True,
            )
            return
        # Kick the drain directly: the enqueuing process may be the same one
        # that owns the executor, and a conversation sitting idle would
        # otherwise wait for an unrelated turn to finish before continuing.
        try:
            from lucent.services.chat_turns import chat_turn_executor

            await chat_turn_executor.drain_session(
                session_id,
                organization_id=org_id,
                user_id=session.get("user_id"),
                pool=await _get_pool(),
            )
        except Exception:
            logger.debug("Could not kick the inbox drain", exc_info=True)



def _report_dedupe_key(signal: dict[str, Any], card: dict[str, Any]) -> str:
    """Identity of one reported outcome, shared by the card and the queue row.

    ``pg_notify`` is at-least-once by nature and the catch-up sweep re-derives
    the same outcomes from durable state, so the same completion can be handled
    two or three times. Both the card and the inbox row key off this value, which
    is what keeps a replay from adding a second card *or* a second turn.
    """
    key = str(card.get("dedupe_key") or "").strip()
    if key:
        return key
    return f"{signal.get('request_id') or ''}:{signal.get('kind') or ''}"


def _report_input_text(signal: dict[str, Any], card: dict[str, Any]) -> str:
    """The message text a background outcome contributes to the conversation.

    Written as an observation, never as an instruction: the model must read it
    as "this is what happened", not as the person granting new authority. It
    names the outcome and what it produced so the agent can decide whether to
    act on it.

    The prompt used to be the *card* body, which read like a status report to a
    human. A continuation turn needs the agent's own framing: what settled, and
    what it now owns.
    """
    kind = str(signal.get("kind") or "")
    headline = str(card.get("headline") or "").strip()
    body = str(card.get("body") or "").strip()
    status = kind.split(".", 1)[1] if "." in kind else kind
    subject = "request" if kind.startswith("request.") else "task"
    lines = [
        f"[background event] The {subject} this conversation delegated has moved "
        f"to '{status}'.",
    ]
    if headline:
        lines.append(headline)
    if body:
        lines.append(body)
    guidance = str(card.get("guidance") or "").strip()
    if guidance:
        lines.extend([
            "",
            "What this means for you:",
            guidance,
        ])
    lines.extend([
        "",
        "This is an automated event, not a message from the person. Continue the "
        "work if there is work to do; if you need a decision only they can make, "
        "ask them with `ask_user`.",
    ])
    return "\n".join(line for line in lines if line is not None).strip()


def _severity_for(status: str) -> str:
    if status in {"failed", "needs_rework"}:
        return "attention"
    if status in {"completed"}:
        return "success"
    if status in {"review", "needs_review"}:
        return "review"
    if status in {"cancelled"}:
        return "muted"
    return "info"


async def _get_pool():
    from lucent.db import get_pool

    return await get_pool()


subagent_report_service = SubagentReportService()
