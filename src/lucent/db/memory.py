"""Memory repository for Lucent.

Handles CRUD operations for memories including search functionality.
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from math import ceil, isfinite
from time import monotonic
from typing import Any, Final
from uuid import UUID

import asyncpg
from asyncpg import Pool

from lucent.db.pool import (
    AuthorizedDatabasePool,
    AuthorizedQueryError,
    AuthTablePolicy,
    get_authorized_pool_for_user,
    scoped_acquire_on,
)
from lucent.metrics import metrics
from lucent.models.repo_names import normalize_repository_full_name
from lucent.models.validation import (
    validate_memory_content_length,
    validate_memory_content_size,
)
from lucent.settings import (
    search_exclude_archived_enabled,
    search_vector_enabled,
    search_vitality_boost_alpha,
    search_vitality_boost_enabled,
    shadow_forget_enabled,
)

logger = logging.getLogger(__name__)


# ── Clearance-driven memory usage reads ────────────────────────────────────
#
# Memories follow the definitions/schedules pattern: *use* (search, detail
# reads, tags, export) is clearance-driven and default-deny — ownership
# (migration 123) and org/user/group read grants live in auth_clearances
# (migration 129 retired memory_access_grants; the cosmetic `memories.shared`
# column itself was retired in 132 — the org read clearance is the only
# source of truth for "visible to the whole org"). A plain pool used for
# a usage read is fail-closed. Management reads (admin/owner routes, task
# claim/release, vitality scorers, import) stay on the legacy org-scoped
# path.
#
# Principal mapping for scoped daemon keys lives in the repo methods via
# `_usage_pool`: an `org_shared_only` daemon key acts as the org's
# daemon-service identity (it holds no owner clearances, so it matches only org
# read clearances); an unscoped daemon-service:{org_id} key acts as the org's
# first owner — the daemon works for the owner.

MEMORY_AUTH_POLICY: Final[AuthTablePolicy] = AuthTablePolicy(
    "memories", direct_columns=()
)

MEMORY_FAIL_CLOSED_MSG = (
    "Memories usage reads require an AuthorizedDatabasePool built for the "
    "memories policy (usage is clearance-driven and default-deny)"
)


async def get_authorized_memories_pool(
    pool: Pool,
    user: dict[str, Any],
    required_clearance: str = "read",
) -> AuthorizedDatabasePool:
    """Authorized pool for memory usage reads as this principal."""
    return await get_authorized_pool_for_user(
        pool, user, MEMORY_AUTH_POLICY, required_clearance
    )


_GRANTEE_TO_PRINCIPAL: Final[dict[str, str]] = {
    "organization": "org",
    "user": "user",
    "group": "group",
}


async def get_first_memory_owner(
    pool: Pool, organization_id: UUID | str | None
) -> dict[str, Any] | None:
    """The org's first owner user by created_at — the real user daemon
    activity attributes to (None when the org has no owner user)."""
    if organization_id is None:
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT id::text,
                      COALESCE(display_name, email, 'unknown') AS display_name
               FROM users
               WHERE organization_id = $1::uuid AND role = 'owner'
               ORDER BY created_at ASC
               LIMIT 1""",
            str(organization_id),
        )
    if row is None:
        return None
    return {
        "id": row["id"],
        "display_name": row["display_name"],
        "organization_id": str(organization_id),
    }


# ── Memory attribution ────────────────────────────────────────────────────
#
# `memories.username` is *attribution*, not content. It identifies the
# principal that owns the memory (memories.user_id) and must never carry
# caller-supplied text such as a chat session title, a first user message, or
# a request name. The single resolution rule lives here so every writer gets
# the same answer:
#
#   1. user_id set  -> the owning user's display_name, then email, then the
#                      user id as a last resort.
#   2. user_id unset -> the registered system principal constant.
#
# A writer may name a registered system principal instead of a user (daemon
# activity that is not attributable to a person). Any other caller-supplied
# string is coerced to the resolved identity and logged — a caller can never
# reach the column with free text.

SYSTEM_MEMORY_AUTHOR: Final[str] = "System"

# Registered non-user principals. "Lucent Daemon" predates the user-backed
# daemon identity; migration 129 reassigns legacy rows to the owning user's
# display name, but current writers may still attribute daemon work to it.
SYSTEM_MEMORY_PRINCIPALS: Final[frozenset[str]] = frozenset(
    {SYSTEM_MEMORY_AUTHOR, "Lucent Daemon"}
)

_USERNAME_MAX_LENGTH = 255


async def resolve_memory_username(
    pool: Pool,
    user_id: UUID | str | None,
) -> str:
    """Resolve the attribution name for a memory owned by ``user_id``.

    This is the one place author identity is derived. It reads the ``users``
    record — a cross-tenant identity table, so no tenant GUC binding is
    needed — and never inspects session or message content.

    Fallbacks: ``users.display_name`` -> ``users.email`` -> ``str(user_id)``;
    with no ``user_id`` at all, the system principal constant.
    """
    if user_id is None:
        return SYSTEM_MEMORY_AUTHOR

    # An AuthorizedDatabasePool only rewrites its configured tables
    # (``memories``); a ``users`` read on it fails closed with
    # AuthorizedQueryError. ``users`` is a cross-tenant identity table with no
    # per-tenant predicate, so read it on the raw pool exactly as
    # UserRepository does (db/user.py: "users is a cross-tenant identity
    # table ... reads/writes here bind by unique id/external_id").
    raw_pool = getattr(pool, "pool", pool)
    async with raw_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT NULLIF(display_name, '') AS display_name, "
            "NULLIF(email, '') AS email "
            "FROM users WHERE id = $1::uuid",
            str(user_id),
        )

    if row is not None:
        if row["display_name"]:
            return str(row["display_name"])[:_USERNAME_MAX_LENGTH]
        if row["email"]:
            return str(row["email"])[:_USERNAME_MAX_LENGTH]
    return str(user_id)[:_USERNAME_MAX_LENGTH]


def _coerce_memory_username(claimed: str | None, resolved: str) -> str:
    """Return the only value allowed into ``memories.username``.

    A registered system principal is accepted as claimed. Anything else is
    coerced to ``resolved`` (the owning user's identity). Coercion rather than
    rejection keeps an attribution mismatch from failing a user action —
    memory creation during review, import, or chat capture — while the column
    still cannot hold caller text.
    """
    claimed = (claimed or "").strip()
    if claimed in SYSTEM_MEMORY_PRINCIPALS:
        return claimed[:_USERNAME_MAX_LENGTH]
    if claimed and claimed != resolved:
        logger.warning(
            "memory attribution coerced: caller-supplied username %r -> %r "
            "(username is derived from user_id, never caller text)",
            claimed[:_USERNAME_MAX_LENGTH],
            resolved,
        )
    return resolved


@dataclass(slots=True, frozen=True)
class MemoryShadowScoreModel:
    """Typed row model for memory_shadow_scores sidecar entries."""

    memory_id: UUID
    strategy: str
    score: float | None
    shadow_action: str | None
    signals: dict[str, Any]
    computed_at: datetime
    divergence_tag: str | None


class VersionConflictError(Exception):
    """Raised when an optimistic locking version check fails."""

    def __init__(self, memory_id: UUID, expected_version: int, actual_version: int):
        self.memory_id = memory_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Version conflict for memory {memory_id}: "
            f"expected {expected_version}, actual {actual_version}"
        )


# Unguarded content updates may not discard most of an existing memory.
# A writer that never possessed the full text (e.g. a review agent rewriting
# a 7200-char document from a 200-char excerpt) must not be able to replace
# it silently; it has to pass expected_version to confirm the overwrite.
_CONTENT_SHRINK_GUARD_MIN_CHARS = 500


class ContentShrinkError(Exception):
    """Raised when an unguarded update would discard most of a memory's content."""

    def __init__(self, memory_id: UUID, existing_length: int, new_length: int):
        self.memory_id = memory_id
        self.existing_length = existing_length
        self.new_length = new_length
        super().__init__(
            f"Refusing to replace {existing_length} characters of memory "
            f"{memory_id} content with {new_length} characters without "
            f"expected_version"
        )


class DuplicateTechnicalMemoryError(Exception):
    """Raised when a file-scoped technical memory already exists."""

    def __init__(self, existing_memory: dict[str, Any], repo: str, filename: str):
        self.existing_memory = existing_memory
        self.repo = repo
        self.filename = filename
        self.memory_id = existing_memory["id"]
        self.can_update = existing_memory.get("user_id") is not None
        super().__init__(self.message)

    @property
    def message(self) -> str:
        return (
            "A technical memory already exists for "
            f"{self.repo}:{self.filename} with ID {self.memory_id}. "
            "Update that memory instead of creating a duplicate. "
            "Use update_memory with that ID and intelligently combine the new information "
            "with the existing memory: preserve durable facts, merge non-overlapping details, "
            "reconcile conflicts explicitly, carry forward useful tags/references/metadata, "
            "and do not simply overwrite the existing content. If you do not have permission "
            "to update that shared memory, do not create a duplicate; ask the owner, an admin, "
            "or a daemon-managed workflow to merge the new information."
        )


def _vector_literal(vector: Sequence[float]) -> str:
    """Render a Python vector as pgvector's text form (``[v1,v2,...]``).

    asyncpg has no codec for the ``vector`` type, so every vector crosses the
    wire as a string and is cast in SQL (``$n::vector``). Keeping the format in
    one place means the write path and the query path cannot disagree about
    precision or separators.
    """
    return "[" + ",".join(f"{value:.8f}" for value in vector) + "]"


async def _embedding_for_write(
    content: str,
) -> tuple[str | None, str | None, datetime | None]:
    """Compute the embedding columns for a memory write. Never raises.

    Returns ``(vector_literal, embedding_model, embedded_at)``, or three
    ``None`` values when vector search is disabled or the encoder is
    unavailable. The vector is passed in pgvector's text form and cast in SQL
    (``$n::vector``) because asyncpg has no codec for the ``vector`` type.

    Fail-open is the contract: a memory must never fail to save because its
    embedding could not be computed. The encoder import is lazy so a broken or
    absent ``fastembed`` install — or an import cycle — degrades to a NULL
    embedding with a warning instead of breaking the memory repository.
    """
    if not search_vector_enabled():
        return None, None, None
    try:
        from lucent.memory.embeddings import (
            EMBEDDING_DIMENSIONS,
            embed_text,
            embedding_model_id,
        )

        vector = await asyncio.to_thread(embed_text, content)
        if vector is None:
            return None, None, None
        # Validate at the DB boundary, not just in the encoder. A vector of the
        # wrong width or with a non-finite component would make the INSERT
        # itself fail (``vector(384)`` column / pgvector rejects ``nan``), i.e.
        # the memory would NOT save — exactly what fail-open forbids. Treat it
        # as an encoder failure and write NULL instead.
        if len(vector) != EMBEDDING_DIMENSIONS or not all(
            isfinite(value) for value in vector
        ):
            logger.warning(
                "memory_embedding_write_rejected",
                extra={
                    "event": "memory_embedding_write_rejected",
                    "dimensions": len(vector),
                    "expected_dimensions": EMBEDDING_DIMENSIONS,
                    "all_finite": all(isfinite(value) for value in vector),
                },
            )
            return None, None, None
        return _vector_literal(vector), embedding_model_id(), datetime.now(UTC)
    except Exception as exc:  # pragma: no cover - defensive, encoder already fails open
        logger.warning(
            "memory_embedding_write_failed",
            extra={"event": "memory_embedding_write_failed", "error": str(exc)},
        )
        return None, None, None


async def _embedding_for_query(query: str) -> tuple[str | None, str | None]:
    """Compute the query vector for the semantic search arm. Never raises.

    Returns ``(vector_literal, embedding_model_id)``, or ``(None, None)`` when
    the vector flag is off or the encoder is unavailable for this call. A
    ``(None, None)`` result is the caller's signal to emit exactly the
    pre-vector SQL: no vector parameter, no vector predicate, no composite
    score — so an unavailable encoder degrades to today's lexical behaviour
    rather than an empty result set.

    The import is lazy for the same reason as the write path: importing this
    module must stay cheap and must not require the model to be present.
    """
    if not search_vector_enabled():
        return None, None
    try:
        from lucent.memory.embeddings import (
            EMBEDDING_DIMENSIONS,
            embed_text,
            embedding_model_id,
        )

        vector = await asyncio.to_thread(embed_text, query)
        if vector is None:
            return None, None
        # Validate at the wire boundary for the same reason as the write
        # path: a wrong-width or non-finite vector makes ``$n::vector`` itself
        # fail against the ``vector(384)`` column, which would turn a soft
        # encoder problem into a failed search. Treat it as "encoder
        # unavailable for this call" so the statement degrades to the
        # pre-vector lexical path instead.
        if len(vector) != EMBEDDING_DIMENSIONS or not all(
            isfinite(value) for value in vector
        ):
            logger.warning(
                "memory_embedding_query_rejected",
                extra={
                    "event": "memory_embedding_query_rejected",
                    "dimensions": len(vector),
                    "expected_dimensions": EMBEDDING_DIMENSIONS,
                    "all_finite": all(isfinite(value) for value in vector),
                },
            )
            return None, None
        return _vector_literal(vector), embedding_model_id()
    except Exception as exc:  # pragma: no cover - defensive, encoder already fails open
        logger.warning(
            "memory_embedding_query_failed",
            extra={"event": "memory_embedding_query_failed", "error": str(exc)},
        )
        return None, None


class MemoryRepository:
    """Repository for memory CRUD operations."""

    TRUNCATE_LENGTH = 1000

    # Hybrid retrieval admits a row only when the row contains EVERY term of
    # the query's *anchored core*: its first ``TERM_COVERAGE_CORE_TERMS``
    # content terms, in the order the caller typed them. Postgres decides which
    # tokens are content terms; ``ts_debug`` preserves order, whereas
    # ``tsvector_to_array`` sorts lexemes and would let the core shift when a
    # newly appended word sorts earlier.
    #
    # This is the monotone replacement for the old
    # ``GREATEST(1, LEAST(CEIL(terms * 0.67), 3))`` rule. That rule stopped
    # growing at 3, so a query with four or more terms demanded only 3 of them
    # and adding a word could only ADD candidates: the 3-term query (all 3
    # required) was strictly narrower than the 4-term query (3 of 4) — 7 vs 49
    # rows on the live corpus. A bare fraction cannot fix that, because every
    # fraction below 1 has a flat step somewhere (ceil(3*0.67) ==
    # ceil(4*0.67) == 3), and a flat step is exactly where widening happens.
    # Requiring the whole anchored core is the count rule that is provably
    # nested:
    #     admitted(query + extra terms) ⊆ admitted(query)
    # for every appended term, because the core of a longer query is a
    # superset of the core of every shorter prefix of it.
    #
    # Queries of 1-4 content terms therefore keep exact all-term behaviour
    # (1→1, 2→2, 3→3, 4→4); longer queries admit on their first four content
    # terms, so extra words can sharpen ranking but never widen the result set.
    # Off-domain queries ("xylophone quantum banana zeppelin") still match 0
    # rows because none of their terms occur at all.
    TERM_COVERAGE_CORE_TERMS = 4

    # Cosine-similarity floor for the semantic arm. A long, many-concept query
    # embeds near the corpus centroid, so a fixed floor lets it admit a large
    # share of the corpus as "paraphrase". Scale the floor with the query's
    # word count: one- and two-word queries keep the calibrated 0.55, and each
    # word beyond two adds ``VECTOR_MIN_SIMILARITY_STEP`` up to
    # ``VECTOR_MIN_SIMILARITY_MAX``. Word count (not stemmed-term count) is
    # deliberate: an exact identifier — a UUID, a path, an error string — is
    # one or two words and must keep the base floor even though Postgres splits
    # it into several lexemes.
    VECTOR_MIN_SIMILARITY = 0.55
    VECTOR_MIN_SIMILARITY_STEP = 0.03
    VECTOR_MIN_SIMILARITY_MAX = 0.75

    # Absolute relevance floor for the term-coverage branch. Requiring the
    # anchored core removes most false positives, but a query whose core terms
    # are individually common ("test", "user") can still co-occur in an
    # unrelated memory. Measured on the live corpus, the weighted relevance
    # score separates those cleanly — junk queries top out around 0.19 while
    # genuine matches start around 0.27 — so a 0.30 floor removes them and
    # keeps ~98% of real hits. 0.30 is the same floor the message-lookup hook
    # already uses for injection.
    MIN_RELEVANCE_SCORE = 0.30

    # Mapping from goal metadata.status → lifecycle_stage.
    # Only applied for goal-type memories.  Other types may have different
    # lifecycle semantics and are left untouched.
    _GOAL_STATUS_TO_LIFECYCLE: dict[str, str] = {
        "active": "active",
        "paused": "active",       # planner filters paused goals via metadata.status
        "completed": "archived",
        "done": "archived",
        "abandoned": "archived",
        "cancelled": "archived",
    }
    _ACTIVE_REQUEST_STATUSES: tuple[str, ...] = ("pending", "planned", "in_progress")

    # Shared column lists to avoid repetition across queries
    _FULL_COLUMNS = (
        "id, username, type, content, tags, importance, related_memory_ids, metadata, "
        "created_at, updated_at, deleted_at, user_id, "
        "organization_id, last_accessed_at, version, "
        "lifecycle_stage, vitality_score, vitality_computed_at"
    )

    async def is_daemon_authored(self, memory: Mapping[str, Any]) -> bool:
        """Return whether a memory was authored by a daemon principal."""
        if memory.get("username") == "Lucent Daemon" and "daemon" in (
            memory.get("tags") or []
        ):
            return True

        owner_id = memory.get("user_id")
        if owner_id is None:
            return False
        # users is a cross-tenant identity table — this daemon identity
        # resolution needs no tenant GUC binding.
        async with self.pool.acquire() as conn:
            return bool(
                await conn.fetchval(
                    """SELECT EXISTS (
                           SELECT 1 FROM users
                           WHERE id = $1::uuid
                             AND (
                                 role = 'daemon'
                                 OR external_id LIKE 'daemon-service:%'
                             )
                       )""",
                    str(owner_id),
                )
            )
    _SEARCH_COLUMNS = (
        "id, username, type, content, tags, importance, related_memory_ids, "
        "metadata, created_at, updated_at, user_id, organization_id, last_accessed_at, "
        "lifecycle_stage, vitality_score"
    )
    _SHADOW_SCORE_COLUMNS = (
        "memory_id, strategy, score, shadow_action, signals, computed_at, divergence_tag"
    )

    def __init__(self, pool: Pool):
        self.pool = pool

    # ── Clearance-driven usage reads ──────────────────────────────────────

    async def _usage_pool(
        self,
        requesting_user_id: UUID | str | None,
        requesting_org_id: UUID | str | None,
        *,
        memory_scope: str | None = None,
        required_clearance: str = "read",
    ) -> Pool:
        """Clearance-mode read pool for memory *use* as the requesting
        principal.

        A repo already bound to an AuthorizedDatabasePool is used as-is
        (a pool without the memories policy fails closed). A plain pool is
        authorized on the fly from the requesting identity:

        - a normal user or a human-scoped key acts as itself,
        - an `org_shared_only` daemon key acts as the org's daemon-service
          identity (clearance reads only; it owns nothing),
        - an unscoped daemon-service:{org_id} key acts as the org's first
          owner — the daemon works for the owner.
        """
        if isinstance(self.pool, AuthorizedDatabasePool):
            if "memories" not in self.pool.table_names:
                raise AuthorizedQueryError(
                    "Memory usage reads require an AuthorizedDatabasePool "
                    f"carrying the memories policy; got {list(self.pool.table_names)}"
                )
            return self.pool

        if requesting_user_id is None or requesting_org_id is None:
            raise TypeError(MEMORY_FAIL_CLOSED_MSG)

        # users is a cross-tenant identity table — daemon identity resolution
        # needs no tenant GUC binding.
        async with self.pool.acquire() as conn:
            identity = await conn.fetchrow(
                "SELECT role, external_id FROM users WHERE id = $1::uuid",
                str(requesting_user_id),
            )

        external_id = (
            identity["external_id"] if identity and identity["external_id"] else ""
        )
        # Only the per-org identity is recognized. The bare legacy
        # 'daemon-service' account was retired: it had no credentials, yet held
        # 1,248 memory clearances, so recognizing it by name kept a dormant
        # privilege path alive.
        daemon_like = identity is not None and (
            identity["role"] == "daemon"
            or external_id.startswith("daemon-service:")
        )

        principal_user = {
            "id": str(requesting_user_id),
            "organization_id": str(requesting_org_id),
        }
        if daemon_like and memory_scope != "org_shared_only":
            owner = await get_first_memory_owner(self.pool, requesting_org_id)
            if owner is not None and owner["id"] != principal_user["id"]:
                principal_user["id"] = owner["id"]

        return await get_authorized_memories_pool(
            self.pool, principal_user, required_clearance=required_clearance
        )

    @staticmethod
    def _normalize_vitality_score(vitality_score: float | None) -> float:
        """Normalize vitality into a bounded [0.0, 1.0] interval."""
        if vitality_score is None:
            return 0.5
        return max(0.0, min(1.0, float(vitality_score)))

    @classmethod
    def _vitality_boosted_rank(
        cls,
        *,
        similarity_score: float,
        vitality_score: float | None,
        alpha: float,
    ) -> float:
        """Apply phase-2 vitality boost to a base similarity score."""
        centered_vitality = cls._normalize_vitality_score(vitality_score) - 0.5
        return similarity_score + (alpha * centered_vitality)

    @staticmethod
    def _row_field(row: Mapping[str, Any] | Any, key: str, default: Any = None) -> Any:
        """Read a field from dict-like rows (dict/asyncpg.Record)."""
        if isinstance(row, Mapping):
            return row.get(key, default)
        if hasattr(row, "keys") and key in row.keys():
            return row[key]
        return default

    @staticmethod
    def _canonical_created_at(created_at: Any) -> datetime:
        """Normalize created_at for deterministic canonical sorting."""
        if isinstance(created_at, datetime):
            dt = created_at
        elif isinstance(created_at, str):
            try:
                dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            except ValueError:
                return datetime.max.replace(tzinfo=UTC)
        else:
            return datetime.max.replace(tzinfo=UTC)

        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    @classmethod
    def select_canonical(
        cls, rows: list[Mapping[str, Any] | Any]
    ) -> Mapping[str, Any] | Any | None:
        """Pick canonical consolidation target by vitality, then completeness, then age.

        Ordering:
        1. Highest vitality_score first (NULL treated as 0.5)
        2. Highest importance first
        3. Oldest created_at first
        4. Lowest stringified id for deterministic final tie-break
        """
        if not rows:
            return None

        ranked = sorted(
            rows,
            key=lambda row: (
                -cls._normalize_vitality_score(cls._row_field(row, "vitality_score")),
                -int(cls._row_field(row, "importance", 0) or 0),
                cls._canonical_created_at(cls._row_field(row, "created_at")),
                str(cls._row_field(row, "id", "")),
            ),
        )
        return ranked[0]

    async def create(
        self,
        username: str | None,
        type: str,
        content: str,
        tags: list[str] | None = None,
        importance: int = 5,
        related_memory_ids: list[UUID] | None = None,
        metadata: dict[str, Any] | None = None,
        user_id: UUID | None = None,
        organization_id: UUID | None = None,
        shared: bool = False,
        daemon_reader_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Create a new memory.

        Args:
            username: A *claim* only. The stored attribution is always derived
                from ``user_id`` (display name -> email -> id) except that a
                registered system principal may be named explicitly. Any
                other string is coerced; see :func:`_coerce_memory_username`.
            type: The type of memory.
            content: The main content of the memory.
            tags: Optional list of tags.
            importance: Importance rating (1-10).
            related_memory_ids: Optional list of related memory UUIDs.
            metadata: Optional type-specific metadata.
            user_id: Optional user ID (foreign key to users table).
            organization_id: Optional organization ID (for efficient org-scoped queries).
            shared: Semantic "visible to other org members" intent — files the
                org read clearance (the shared column is retired; this no
                longer writes one).
            daemon_reader_id: When a daemon key's write is attributed to the
                org's first owner, the daemon key's own user id — it files a
                read clearance so the daemon can still find what it authored
                (e.g. its environment assessment) without exposing the memory
                to org members, who are otherwise untouched.

        Returns:
            The created memory record.

        Raises:
            MemoryContentTooLargeError: If content exceeds the limit for its
                type. Raised before the embedding call, so no vector is
                computed and no row is written.
        """
        # Size is enforced here, in the single choke point every writer passes
        # through, and before the embedding/INSERT below. Metadata is exempt.
        validate_memory_content_size(type, content)

        # Attribution is derived here and cannot be supplied by the caller:
        # this is the single choke point every memory writer passes through.
        resolved_username = await resolve_memory_username(self.pool, user_id)
        username = _coerce_memory_username(username, resolved_username)

        metadata = self.normalize_metadata_for_storage(type, metadata)
        duplicate = await self.find_duplicate_technical_file_memory(
            metadata=metadata,
            requesting_user_id=user_id,
            requesting_org_id=organization_id,
        )
        if duplicate is not None:
            scope = self._technical_file_scope(metadata)
            if scope is not None:
                raise DuplicateTechnicalMemoryError(
                    existing_memory=duplicate,
                    repo=scope["repo"],
                    filename=scope["filename"],
                )

        # Auto-sync lifecycle_stage for goal memories created with an
        # initial metadata.status (e.g. importing a completed goal).
        initial_stage = self._resolve_goal_lifecycle_stage(type, metadata)
        # Embedding is computed before the row is written and is fail-open:
        # on any encoder problem all three columns stay NULL (see
        # _embedding_for_write). It is deliberately not part of
        # _FULL_COLUMNS/_SEARCH_COLUMNS — the vector is selected only where it
        # is ranked.
        embedding_literal, embedding_model, embedded_at = await _embedding_for_write(content)
        if initial_stage and initial_stage != "active":
            query = f"""
                INSERT INTO memories (username, type, content, tags,
                    importance, related_memory_ids, metadata,
                    user_id, organization_id, lifecycle_stage,
                    embedding, embedding_model, embedded_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                        $11::vector, $12, $13)
                RETURNING {self._FULL_COLUMNS}
            """
            logger.info(
                "lifecycle auto-sync on create: goal memory with status=%s → lifecycle_stage=%s",
                metadata.get("status") if metadata else None,
                initial_stage,
            )
        else:
            query = f"""
                INSERT INTO memories (username, type, content, tags,
                    importance, related_memory_ids, metadata,
                    user_id, organization_id,
                    embedding, embedding_model, embedded_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9,
                        $10::vector, $11, $12)
                RETURNING {self._FULL_COLUMNS}
            """

        # Sharing is now managed by the tool layer with type-based defaults.
        # Goals are no longer force-shared here — the daemon processes goals
        # per-user with scoped keys, so it doesn't need org-wide visibility.

        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id) as conn:
            # Validate related memory IDs exist and are not deleted
            if related_memory_ids:
                await self._validate_related_ids(related_memory_ids, conn=conn)

            create_params: list[Any] = [
                username,
                type,
                content,
                tags or [],
                importance,
                [str(uid) for uid in (related_memory_ids or [])],
                metadata or {},
                str(user_id) if user_id else None,
                str(organization_id) if organization_id else None,
            ]
            if initial_stage and initial_stage != "active":
                create_params.append(initial_stage)
            create_params.extend([embedding_literal, embedding_model, embedded_at])

            row = await conn.fetchrow(query, *create_params)
            if shared and organization_id is not None:
                # Org-wide sharing = an org read clearance (grants retired in 129).
                await conn.execute(
                    """INSERT INTO auth_clearances
                           (auth_id, role, principal_type, principal_id, granted_by)
                       SELECT auth_id, 'read', 'org', $2, $3
                       FROM memories WHERE id = $1
                       ON CONFLICT (auth_id, principal_type, principal_id, role)
                       DO NOTHING""",
                    row["id"],
                    str(organization_id),
                    str(user_id) if user_id else None,
                )
            if daemon_reader_id is not None and user_id is not None and daemon_reader_id != user_id:
                # The daemon attributed its write to the owner (the daemon
                # works for the owner): the daemon key keeps a read clearance
                # on what it authored, so its org_shared_only searches still
                # reach its own artifacts.
                await conn.execute(
                    """INSERT INTO auth_clearances
                           (auth_id, role, principal_type, principal_id, granted_by)
                       SELECT auth_id, 'read', 'user', $2, $3
                       FROM memories WHERE id = $1
                       ON CONFLICT (auth_id, principal_type, principal_id, role)
                       DO NOTHING""",
                    row["id"],
                    str(daemon_reader_id),
                    str(user_id),
                )

        return self._row_to_dict(row)

    @classmethod
    def normalize_metadata_for_storage(
        cls,
        memory_type: str,
        metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Normalize metadata fields used for technical file dedupe.

        File-scoped technical memories use ``metadata.repo`` and
        ``metadata.filename`` as their duplicate key. Keep the stored metadata
        consistent enough that callers do not need a later consolidation pass
        just to derive ``metadata.directory`` from the filename.
        """
        normalized = dict(metadata or {})
        if memory_type != "technical":
            return normalized

        repo = cls._clean_repo(normalized.get("repo"), strict=True)
        filename = cls._clean_path(normalized.get("filename"))
        directory = cls._normalize_directory(normalized.get("directory"))

        if repo:
            normalized["repo"] = repo
        if filename:
            normalized["filename"] = filename
            normalized["directory"] = cls._parent_directory(filename)
        elif directory is not None:
            normalized["directory"] = directory

        return normalized

    async def find_duplicate_technical_file_memory(
        self,
        *,
        metadata: dict[str, Any] | None,
        requesting_user_id: UUID | None,
        requesting_org_id: UUID | None,
        memory_scope: str | None = None,
        exclude_id: UUID | None = None,
    ) -> dict[str, Any] | None:
        """Find an accessible existing technical memory for the same file.

        The duplicate boundary mirrors ordinary memory access: the caller's
        clearance view (own memories plus read grants in the same org). Private
        memories the caller cannot read do not block creation because their
        existence is not visible to them.
        """
        scope = self._technical_file_scope(metadata)
        if scope is None:
            return None

        usage = await self._usage_pool(
            requesting_user_id, requesting_org_id, memory_scope=memory_scope
        )

        conditions = [
            "type = 'technical'",
            "deleted_at IS NULL",
            "COALESCE(lifecycle_stage, 'active') != 'forgotten'",
            "lower(metadata->>'repo') = $1",
            "lower(metadata->>'filename') = $2",
            "organization_id = $3::uuid",
        ]
        params: list[Any] = [scope["repo"], scope["filename"], str(requesting_org_id)]
        param_idx = 4

        if exclude_id is not None:
            conditions.append(f"id != ${param_idx}::uuid")
            params.append(str(exclude_id))
            param_idx += 1

        where_clause = " AND ".join(conditions)
        query = f"""
            SELECT {self._FULL_COLUMNS}
            FROM memories
            WHERE {where_clause}
            ORDER BY
                CASE WHEN user_id = ${param_idx}::uuid THEN 0 ELSE 1 END,
                updated_at DESC,
                created_at ASC
            LIMIT 1
        """
        params.append(str(requesting_user_id))

        async with usage.acquire() as conn:
            row = await conn.fetchrow(query, *params)

        return self._row_to_dict(row) if row else None

    @classmethod
    def _technical_file_scope(cls, metadata: dict[str, Any] | None) -> dict[str, str] | None:
        if not isinstance(metadata, dict):
            return None
        repo = cls._clean_repo(metadata.get("repo"))
        filename = cls._clean_path(metadata.get("filename"))
        if not repo or not filename:
            return None
        return {"repo": repo.lower(), "filename": filename.lower()}

    @staticmethod
    def _clean_repo(value: Any, *, strict: bool = False) -> str | None:
        if not isinstance(value, str):
            return None
        cleaned = value.strip().strip("`'\" ")
        if not cleaned:
            return None
        try:
            return normalize_repository_full_name(cleaned)
        except ValueError:
            if strict:
                raise
            return None

    @staticmethod
    def _clean_path(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        cleaned = value.strip().strip("`'\" ").replace("\\", "/")
        cleaned = cleaned.removeprefix("./")
        return cleaned or None

    @classmethod
    def _normalize_directory(cls, value: Any) -> str | None:
        cleaned = cls._clean_path(value)
        if not cleaned:
            return None
        if cls._looks_like_file_path(cleaned):
            return cls._parent_directory(cleaned)
        return cleaned.rstrip("/") + "/"

    @staticmethod
    def _looks_like_file_path(path: str) -> bool:
        name = path.rstrip("/").rsplit("/", 1)[-1]
        return "." in name and not path.endswith("/")

    @staticmethod
    def _parent_directory(filename: str) -> str | None:
        if "/" not in filename:
            return None
        return filename.rsplit("/", 1)[0] + "/"

    async def get(
        self,
        memory_id: UUID,
        organization_id: UUID | str | None = None,
        user_id: UUID | str | None = None,
    ) -> dict[str, Any] | None:
        """Get a memory by ID (no access control).

        Args:
            memory_id: The UUID of the memory to retrieve.
            organization_id: Caller org — tenant GUC binding for scoped_acquire.
            user_id: Caller user id — the memories policy's ownership arm.

        Returns:
            The memory record, or None if not found or deleted.
        """
        query = f"""
            SELECT {self._FULL_COLUMNS}
            FROM memories
            WHERE id = $1 AND deleted_at IS NULL
        """

        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id) as conn:
            row = await conn.fetchrow(query, str(memory_id))

        if row is None:
            return None

        return self._row_to_dict(row)

    async def get_memory_state(
        self,
        memory_id: UUID,
        organization_id: UUID | str | None = None,
        user_id: UUID | str | None = None,
    ) -> dict[str, Any] | None:
        """Probe a memory's existence and lifecycle without returning content.

        Used to diagnose why an access-controlled read returned nothing: the
        caller needs to know whether the id never existed, the row was
        soft-deleted, or it exists outside the caller's scope. Returns no
        content or metadata — only identity and lifecycle state.

        Returns:
            None when no row has this id; otherwise a dict with ``id``,
            ``deleted_at`` and ``same_organization``.
        """
        query = """
            SELECT id, organization_id, deleted_at
            FROM memories
            WHERE id = $1
        """

        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as conn:
            row = await conn.fetchrow(query, str(memory_id))

        if row is None:
            return None

        return {
            "id": row["id"],
            "deleted_at": row["deleted_at"],
            "same_organization": (
                organization_id is not None
                and str(row["organization_id"]) == str(organization_id)
            ),
        }

    async def get_accessible(
        self,
        memory_id: UUID,
        user_id: UUID,
        organization_id: UUID,
        memory_scope: str | None = None,
    ) -> dict[str, Any] | None:
        """Get a memory by ID with access control.

        Clearance-driven (default-deny): the memory is returned only when the
        requesting principal holds a read/owner clearance — ownership via
        `user_id`, or an org/user/group read grant (`auth_clearances`).

        When memory_scope is 'user', the principal is the requesting user's
        full view. When memory_scope is 'org_shared_only' (daemon keys), the
        principal matches org read clearances only.

        Args:
            memory_id: The UUID of the memory to retrieve.
            user_id: The ID of the requesting user.
            organization_id: The organization of the requesting user.
            memory_scope: Optional memory scope restriction ('user' or 'org_shared_only').

        Returns:
            The memory record, or None if not found, deleted, or not accessible.
        """
        usage = await self._usage_pool(
            user_id, organization_id, memory_scope=memory_scope
        )
        query = f"""
            SELECT {self._FULL_COLUMNS}
            FROM memories
            WHERE id = $1
              AND deleted_at IS NULL
              AND organization_id = $2::uuid
        """

        async with usage.acquire() as conn:
            row = await conn.fetchrow(query, str(memory_id), str(organization_id))

        if row is None:
            return None

        return self._row_to_dict(row)

    async def get_individual_memory_for_user(
        self, user_id: UUID, organization_id: UUID | str | None = None
    ) -> dict[str, Any] | None:
        """Get the individual memory associated with a user.

        Args:
            user_id: The user's UUID.
            organization_id: The user's organization — required on request
                paths, where no task tenant scope exists.

        Returns:
            The memory record, or None if not found.
        """
        query = f"""
            SELECT {self._FULL_COLUMNS}
            FROM memories
            WHERE type = 'individual'
              AND deleted_at IS NULL
              AND user_id = $1
        """

        async with scoped_acquire_on(
            self.pool,
            user_id=user_id, organization_id=organization_id
        ) as conn:
            row = await conn.fetchrow(query, str(user_id))

        if row is None:
            return None

        return self._row_to_dict(row)

    async def set_shared(
        self,
        memory_id: UUID,
        user_id: UUID,
        shared: bool,
        organization_id: UUID | str | None = None,
    ) -> dict[str, Any] | None:
        """Set the shared status of a memory.

        Only the owner of the memory can change its shared status. The
        org-wide share is stored entirely as an org read clearance — the
        ``memories.shared`` column was retired in migration 132.

        Args:
            memory_id: The UUID of the memory to update.
            user_id: The ID of the requesting user (must be owner).
            shared: Whether to share (True) or unshare (False) the memory.
            organization_id: The requesting user's organization — required on
                request paths, where no task tenant scope exists
                (scoped_acquire fails closed without it).

        Returns:
            The memory record, or None if not found or not owned by user.
        """
        async with scoped_acquire_on(
            self.pool, user_id=user_id, organization_id=organization_id) as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    f"""
                        SELECT {self._FULL_COLUMNS}
                        FROM memories
                        WHERE id = $1 AND user_id = $2 AND deleted_at IS NULL
                    """,
                    str(memory_id),
                    str(user_id),
                )
                if row is None:
                    return None
                if row["organization_id"] is None:
                    return self._row_to_dict(row)
                if shared:
                    # Org-wide share files an org read clearance (129).
                    await conn.execute(
                        """INSERT INTO auth_clearances
                               (auth_id, role, principal_type, principal_id, granted_by)
                           SELECT auth_id, 'read', 'org', $2, $3
                           FROM memories WHERE id = $1
                           ON CONFLICT (auth_id, principal_type, principal_id, role)
                           DO NOTHING""",
                        row["id"],
                        row["organization_id"],
                        str(user_id),
                    )
                else:
                    await conn.execute(
                        """DELETE FROM auth_clearances
                           WHERE auth_id = (SELECT auth_id FROM memories WHERE id = $1)
                             AND role = 'read'
                             AND principal_type = 'org'""",
                        row["id"],
                    )

        return self._row_to_dict(row)

    async def grant_access(
        self,
        memory_id: UUID,
        organization_id: UUID,
        grantee_type: str,
        grantee_id: UUID | None,
        created_by: UUID | None,
    ) -> dict[str, Any]:
        """Grant organization, user, or group read access to a memory.

        The caller must have already passed the ownership/administration check.
        This method validates that the memory and target principal belong to the
        supplied organization so grants cannot cross tenancy boundaries.
        """
        if grantee_type not in {"organization", "user", "group"}:
            raise ValueError("grantee_type must be organization, user, or group")
        if grantee_type == "organization" and grantee_id is not None:
            raise ValueError("organization grants do not take a grantee_id")
        if grantee_type != "organization" and grantee_id is None:
            raise ValueError(f"{grantee_type} grants require a grantee_id")

        async with scoped_acquire_on(
            self.pool, organization_id=organization_id) as conn:
            async with conn.transaction():
                memory_exists = await conn.fetchval(
                    """SELECT EXISTS(
                           SELECT 1 FROM memories
                           WHERE id = $1 AND organization_id = $2 AND deleted_at IS NULL
                       )""",
                    str(memory_id),
                    str(organization_id),
                )
                if not memory_exists:
                    raise ValueError("Memory not found in organization")

                if grantee_type == "user":
                    target_exists = await conn.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM users WHERE id = $1 AND organization_id = $2)",
                        str(grantee_id),
                        str(organization_id),
                    )
                    if not target_exists:
                        raise ValueError("User not found in organization")
                elif grantee_type == "group":
                    target_exists = await conn.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM groups WHERE id = $1 AND organization_id = $2)",
                        str(grantee_id),
                        str(organization_id),
                    )
                    if not target_exists:
                        raise ValueError("Group not found in organization")

                principal_type = _GRANTEE_TO_PRINCIPAL[grantee_type]
                row = await conn.fetchrow(
                    """INSERT INTO auth_clearances
                           (auth_id, role, principal_type, principal_id, granted_by)
                       SELECT m.auth_id, 'read', $3::text,
                              CASE $3 WHEN 'org' THEN $2::uuid ELSE $4::uuid END, $5
                       FROM memories m
                       WHERE m.id = $1
                       ON CONFLICT (auth_id, principal_type, principal_id, role)
                       DO NOTHING
                       RETURNING id, created_at""",
                    str(memory_id),
                    str(organization_id),
                    principal_type,
                    str(grantee_id) if grantee_type != "organization" else None,
                    str(created_by) if created_by else None,
                )
                if row is None:
                    # Clearance already existed (idempotent re-grant).
                    row = await conn.fetchrow(
                        """SELECT c.id, c.created_at
                           FROM memories m
                           JOIN auth_clearances c ON c.auth_id = m.auth_id
                           WHERE m.id = $1
                             AND c.role = 'read'
                             AND c.principal_type = $2::text
                             AND c.principal_id = $3::uuid""",
                        str(memory_id),
                        principal_type,
                        str(organization_id if grantee_type == "organization" else grantee_id),
                    )
        return {
            "id": row["id"],
            "memory_id": str(memory_id),
            "organization_id": str(organization_id),
            "grantee_type": grantee_type,
            "grantee_user_id": grantee_id if grantee_type == "user" else None,
            "grantee_group_id": grantee_id if grantee_type == "group" else None,
            "created_by": created_by,
            "created_at": row["created_at"],
        }

    async def revoke_access(
        self,
        memory_id: UUID,
        organization_id: UUID,
        grantee_type: str,
        grantee_id: UUID | None,
    ) -> bool:
        """Remove one access grant (clearance from the memory's auth_id)."""
        if grantee_type not in {"organization", "user", "group"}:
            raise ValueError("grantee_type must be organization, user, or group")
        if grantee_type == "organization" and grantee_id is not None:
            raise ValueError("organization grants do not take a grantee_id")
        if grantee_type != "organization" and grantee_id is None:
            raise ValueError(f"{grantee_type} grants require a grantee_id")

        principal_type = _GRANTEE_TO_PRINCIPAL[grantee_type]
        principal_id = organization_id if grantee_type == "organization" else grantee_id

        async with scoped_acquire_on(
            self.pool, organization_id=organization_id) as conn:
            async with conn.transaction():
                deleted = await conn.fetchval(
                    """WITH target AS (
                           SELECT m.auth_id
                           FROM memories m
                           WHERE m.id = $1 AND m.organization_id = $2
                       )
                       DELETE FROM auth_clearances c
                       USING target
                       WHERE c.auth_id = target.auth_id
                         AND c.role = 'read'
                         AND c.principal_type = $3::text
                         AND c.principal_id = $4::uuid
                       RETURNING 1""",
                    str(memory_id),
                    str(organization_id),
                    principal_type,
                    str(principal_id),
                )
                if not deleted:
                    return False
        return True

    async def list_access_grants(
        self, memory_id: UUID, organization_id: UUID
    ) -> list[dict[str, Any]]:
        """List configured read grants with safe display names for the UI/API.

        Reads the memory's clearances (grants retired in 129) and maps
        principal columns back to the legacy grantee fields the UI consumes.
        """
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id) as conn:
            rows = await conn.fetch(
                """SELECT c.id, m.id AS memory_id, m.organization_id,
                          c.principal_type, c.principal_id,
                          c.granted_by AS created_by, c.created_at,
                          user_target.display_name AS user_display_name,
                          user_target.email AS user_email,
                          group_target.name AS group_name
                   FROM memories m
                   JOIN auth_clearances c ON c.auth_id = m.auth_id
                   LEFT JOIN users user_target
                       ON c.principal_type = 'user' AND user_target.id = c.principal_id
                   LEFT JOIN groups group_target
                       ON c.principal_type = 'group' AND group_target.id = c.principal_id
                   WHERE m.id = $1 AND m.organization_id = $2
                     AND c.role = 'read'
                   ORDER BY c.principal_type, user_target.display_name, group_target.name""",
                str(memory_id),
                str(organization_id),
            )
        grants: list[dict[str, Any]] = []
        for row in rows:
            grantee_type = {"org": "organization", "user": "user", "group": "group"}[
                row["principal_type"]
            ]
            grants.append(
                {
                    "id": row["id"],
                    "memory_id": row["memory_id"],
                    "organization_id": row["organization_id"],
                    "grantee_type": grantee_type,
                    "grantee_user_id": row["principal_id"] if grantee_type == "user" else None,
                    "grantee_group_id": row["principal_id"] if grantee_type == "group" else None,
                    "created_by": row["created_by"],
                    "created_at": row["created_at"],
                    "user_display_name": row["user_display_name"],
                    "user_email": row["user_email"],
                    "group_name": row["group_name"],
                }
            )
        return grants

    async def org_shared_ids(
        self, memory_ids: list[UUID], organization_id: UUID
    ) -> set[UUID]:
        """Which of the given memories currently carry an org read clearance.

        The source of truth for "visible to the whole org" since the
        ``memories.shared`` column was retired in migration 132. Runs on a
        plain scoped connection: the authorized pools forbid manual
        ``auth_clearances`` references, and this probe is exactly that
        lookup.
        """
        if not memory_ids or organization_id is None:
            return set()
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id) as conn:
            rows = await conn.fetch(
                """SELECT m.id
                   FROM memories m
                   JOIN auth_clearances c ON c.auth_id = m.auth_id
                   WHERE m.id = ANY($1::uuid[]) AND m.organization_id = $2
                     AND c.role = 'read' AND c.principal_type = 'org'""",
                [str(uid) for uid in memory_ids],
                str(organization_id),
            )
        return {row["id"] if isinstance(row["id"], UUID) else UUID(str(row["id"])) for row in rows}

    async def is_org_shared(self, memory_id: UUID, organization_id: UUID) -> bool:
        """Whether the memory currently carries an org read clearance."""
        return memory_id in await self.org_shared_ids([memory_id], organization_id)

    async def update(
        self,
        memory_id: UUID,
        content: str | None = None,
        tags: list[str] | None = None,
        importance: int | None = None,
        related_memory_ids: list[UUID] | None = None,
        metadata: dict[str, Any] | None = None,
        expected_version: int | None = None,
        organization_id: str | None = None,
        user_id: UUID | None = None,
    ) -> dict[str, Any] | None:
        """Update an existing memory.

        Args:
            memory_id: The UUID of the memory to update.
            content: Optional new content.
            tags: Optional new tags.
            importance: Optional new importance rating.
            related_memory_ids: Optional new related memory IDs.
            metadata: Optional new metadata.
            expected_version: If provided, the update only succeeds if the memory's
                current version matches. Raises VersionConflictError on mismatch.
            organization_id: Tenant GUC binding for scoped_acquire.
            user_id: Owner GUC for member-branch visibility. Callers that
                already authorize the target memory (ownership verified in
                the product rule) may omit it.

        Returns:
            The updated memory record, or None if not found.

        Raises:
            VersionConflictError: If expected_version is provided and doesn't match.
            MemoryContentTooLargeError: If the resulting content exceeds the
                limit for the memory's type. Raised before any embedding or
                UPDATE, so an over-limit row (including a grandfathered one
                that this update does not shrink) is left untouched.
        """
        # Enforce the cap on the *resulting* content, not just an explicitly
        # supplied one: an update that only changes tags/metadata still leaves
        # a grandfathered over-limit row over its limit and must fail with the
        # same actionable error. Metadata is exempt. This read runs before the
        # embedding computation and the UPDATE below.
        size_row = None
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id
        ) as size_conn:
            size_row = await size_conn.fetchrow(
                "SELECT type, char_length(content) AS content_length "
                "FROM memories WHERE id = $1 AND deleted_at IS NULL",
                str(memory_id),
            )
        if size_row is not None:
            validate_memory_content_length(
                size_row["type"],
                len(content) if content is not None else size_row["content_length"],
                memory_id=memory_id,
            )

        if metadata is not None:
            metadata_param = metadata
        else:
            metadata_param = None

        # Build dynamic update query
        updates = []
        params = []
        param_idx = 1

        if content is not None:
            updates.append(f"content = ${param_idx}")
            params.append(content)
            param_idx += 1

            # A content change invalidates any stored vector. Re-embed here and
            # write NULL on failure (fail-open): a stale vector would rank the
            # memory by text it no longer contains, so NULL — i.e. "not
            # embedded", which the backfill job picks up — is the honest value.
            embedding_literal, embedding_model, embedded_at = await _embedding_for_write(
                content
            )
            updates.append(f"embedding = ${param_idx}::vector")
            params.append(embedding_literal)
            param_idx += 1
            updates.append(f"embedding_model = ${param_idx}")
            params.append(embedding_model)
            param_idx += 1
            updates.append(f"embedded_at = ${param_idx}")
            params.append(embedded_at)
            param_idx += 1

        if tags is not None:
            updates.append(f"tags = ${param_idx}")
            params.append(tags)
            param_idx += 1

        if importance is not None:
            updates.append(f"importance = ${param_idx}")
            params.append(importance)
            param_idx += 1

        if related_memory_ids is not None:
            updates.append(f"related_memory_ids = ${param_idx}")
            params.append([str(uid) for uid in related_memory_ids])
            param_idx += 1

        if metadata is not None:
            updates.append(
                f"metadata = CASE WHEN type = 'goal' "
                f"THEN metadata || ${param_idx}::jsonb ELSE ${param_idx}::jsonb END"
            )
            params.append(metadata_param)
            param_idx += 1

        # Auto-sync lifecycle_stage for goal-type memories when
        # metadata.status maps to a known lifecycle stage.  Uses a SQL
        # CASE so non-goal rows are never touched.
        #
        # Reconsolidation-on-update (M9 Phase 2, goal 82b41acd): any update
        # that touches a memory currently in 'consolidating' or 'archived'
        # promotes it back to 'active'. 'forgotten' rows are awaiting hard
        # delete and must NOT be reactivated. The goal-sync target wins when
        # both apply (CASE branches are evaluated top-to-bottom).
        # Only apply when the caller actually asked for a real field update —
        # a no-op call still short-circuits to a plain get().
        goal_target_stage: str | None = None
        if metadata is not None:
            goal_target_stage = self._resolve_goal_lifecycle_stage("goal", metadata)

        if updates and goal_target_stage is not None:
            updates.append(
                f"lifecycle_stage = CASE "
                f"WHEN type = 'goal' THEN ${param_idx} "
                f"WHEN lifecycle_stage IN ('consolidating', 'archived') THEN 'active' "
                f"ELSE lifecycle_stage END"
            )
            params.append(goal_target_stage)
            param_idx += 1
            logger.info(
                "lifecycle auto-sync: memory %s metadata.status=%s → lifecycle_stage=%s "
                "(applied only if type=goal)",
                memory_id,
                metadata.get("status") if metadata else None,
                goal_target_stage,
            )
        elif updates:
            updates.append(
                "lifecycle_stage = CASE "
                "WHEN lifecycle_stage IN ('consolidating', 'archived') THEN 'active' "
                "ELSE lifecycle_stage END"
            )

        if not updates:
            return await self.get(
                memory_id, organization_id=organization_id, user_id=user_id
            )

        # Always increment version on update
        updates.append("version = version + 1")

        # Build WHERE clause
        where_parts = [f"id = ${param_idx}"]
        params.append(str(memory_id))
        param_idx += 1

        where_parts.append("deleted_at IS NULL")

        # Shrink guard: an unguarded content update may not discard more than
        # half of a substantial memory. Enforcing it in the UPDATE's WHERE
        # clause makes the check atomic with the write, so a stale writer
        # cannot silently drop content a concurrent writer just appended.
        shrink_guard_applied = content is not None and expected_version is None
        if shrink_guard_applied:
            old_length = "char_length(coalesce(content, ''))"
            where_parts.append(
                f"({old_length} < ${param_idx} "
                f"OR char_length(${param_idx + 1}) * 2 >= {old_length})"
            )
            params.append(_CONTENT_SHRINK_GUARD_MIN_CHARS)
            params.append(content)
            param_idx += 2

        if expected_version is not None:
            where_parts.append(f"version = ${param_idx}")
            params.append(expected_version)
            param_idx += 1

        query = f"""
            UPDATE memories
            SET {", ".join(updates)}
            WHERE {" AND ".join(where_parts)}
            RETURNING {self._FULL_COLUMNS}
        """

        # Use a single connection for validation and update.
        # Bind the caller's org+user GUCs via scoped_acquire; owner
        # authorization is enforced by the product layer before this call.
        async with scoped_acquire_on(
            self.pool,
            organization_id=organization_id, user_id=user_id
        ) as conn:
            if related_memory_ids is not None:
                await self._validate_related_ids(
                    related_memory_ids, exclude_id=memory_id, conn=conn
                )

            row = await conn.fetchrow(query, *params)

        if row is None:
            # Distinguish between "not found", "version mismatch", and a
            # rejected destructive shrink.
            if shrink_guard_applied:
                existing = await self.get(
                    memory_id, organization_id=organization_id, user_id=user_id
                )
                if existing is not None:
                    raise ContentShrinkError(
                        memory_id=memory_id,
                        existing_length=len(existing.get("content") or ""),
                        new_length=len(content or ""),
                    )
            if expected_version is not None:
                existing = await self.get(
                    memory_id, organization_id=organization_id, user_id=user_id
                )
                if existing is not None:
                    raise VersionConflictError(
                        memory_id=memory_id,
                        expected_version=expected_version,
                        actual_version=existing["version"],
                    )
            return None

        return self._row_to_dict(row)

    async def update_goal_milestone(
        self,
        memory_id: UUID,
        milestone_index: int,
        status: str,
        expected_version: int | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Update one indexed goal milestone without replacing goal metadata."""
        if milestone_index < 1:
            raise ValueError("milestone_index must be 1-based and >= 1")
        if status not in {"active", "paused", "completed", "abandoned"}:
            raise ValueError(f"Invalid goal milestone status: {status}")

        async with scoped_acquire_on(
            self.pool, organization_id=org_id) as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    f"""SELECT {self._FULL_COLUMNS}
                        FROM memories
                        WHERE id = $1 AND deleted_at IS NULL
                        FOR UPDATE""",
                    str(memory_id),
                )
                if row is None:
                    return None

                current = self._row_to_dict(row)
                if expected_version is not None and current["version"] != expected_version:
                    raise VersionConflictError(
                        memory_id, expected_version, current["version"]
                    )
                if current["type"] != "goal":
                    raise ValueError("Milestones can only be updated on goal memories")

                metadata = dict(current.get("metadata") or {})
                milestones = metadata.get("milestones")
                if not isinstance(milestones, list):
                    raise ValueError("Goal metadata does not contain a milestone list")
                if milestone_index > len(milestones):
                    raise ValueError(
                        f"milestone_index={milestone_index} is out of range for "
                        f"this goal's {len(milestones)} milestones"
                    )

                milestone = milestones[milestone_index - 1]
                if not isinstance(milestone, dict):
                    raise ValueError("Goal milestone must be an object")
                updated_milestone = dict(milestone)
                updated_milestone["status"] = status
                if status == "completed":
                    updated_milestone["completed_at"] = datetime.now(UTC).isoformat()
                else:
                    updated_milestone.pop("completed_at", None)
                milestones[milestone_index - 1] = updated_milestone
                metadata["milestones"] = milestones

                if all(
                    isinstance(item, dict)
                    and item.get("status") in {"completed", "abandoned"}
                    for item in milestones
                ):
                    metadata["status"] = "completed"
                elif metadata.get("status") == "completed":
                    metadata["status"] = "active"

                lifecycle_stage = self._resolve_goal_lifecycle_stage("goal", metadata)
                updated = await conn.fetchrow(
                    f"""UPDATE memories
                        SET metadata = $2::jsonb,
                            lifecycle_stage = $3,
                            updated_at = NOW(),
                            version = version + 1
                        WHERE id = $1
                        RETURNING {self._FULL_COLUMNS}""",
                    str(memory_id),
                    metadata,
                    lifecycle_stage,
                )

        return self._row_to_dict(updated)

    async def claim_task(
        self,
        memory_id: UUID,
        instance_id: str,
        org_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically claim a pending daemon task for a specific instance.

        Uses SELECT FOR UPDATE to prevent race conditions between instances.
        Only succeeds if the memory has a 'pending' tag and no existing claim.
        Replaces 'pending' with 'claimed-by-{instance_id}' in the tags array.

        Args:
            memory_id: The UUID of the task memory to claim.
            instance_id: The unique identifier of the claiming daemon instance.
            org_id: Tenant GUC binding; without it the claim is fail-closed empty.

        Returns:
            The updated memory record if claimed successfully, or None if the
            task was already claimed or is not in a pending state.
        """
        claim_tag = f"claimed-by-{instance_id}"

        async with scoped_acquire_on(
            self.pool, organization_id=org_id) as conn:
            async with conn.transaction():
                # Lock the row and verify it's still pending
                row = await conn.fetchrow(
                    f"""
                    SELECT {self._FULL_COLUMNS}
                    FROM memories
                    WHERE id = $1
                      AND deleted_at IS NULL
                      AND 'pending' = ANY(tags)
                      AND NOT EXISTS (
                          SELECT 1 FROM unnest(tags) t
                          WHERE t LIKE 'claimed-by-%'
                      )
                    FOR UPDATE SKIP LOCKED
                    """,
                    str(memory_id),
                )

                if row is None:
                    return None

                # Swap 'pending' → claim tag
                new_tags = [t for t in row["tags"] if t != "pending"]
                new_tags.append(claim_tag)

                updated = await conn.fetchrow(
                    f"""
                    UPDATE memories
                    SET tags = $1, version = version + 1
                    WHERE id = $2
                    RETURNING {self._FULL_COLUMNS}
                    """,
                    new_tags,
                    str(memory_id),
                )

                if updated is None:
                    return None

                return self._row_to_dict(updated)

    async def release_claim(
        self,
        memory_id: UUID,
        instance_id: str | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Release a claimed task back to pending state.

        If instance_id is provided, only releases if the task is claimed by that
        specific instance. If None, releases any claim.

        Args:
            memory_id: The UUID of the task memory to release.
            instance_id: Optional — only release if claimed by this instance.
            org_id: Tenant GUC binding; without it the release is fail-closed empty.

        Returns:
            The updated memory record, or None if not found/not claimed.
        """
        async with scoped_acquire_on(
            self.pool, organization_id=org_id) as conn:
            async with conn.transaction():
                if instance_id:
                    claim_tag = f"claimed-by-{instance_id}"
                    row = await conn.fetchrow(
                        f"""
                        SELECT {self._FULL_COLUMNS}
                        FROM memories
                        WHERE id = $1
                          AND deleted_at IS NULL
                          AND $2 = ANY(tags)
                        FOR UPDATE
                        """,
                        str(memory_id),
                        claim_tag,
                    )
                else:
                    row = await conn.fetchrow(
                        f"""
                        SELECT {self._FULL_COLUMNS}
                        FROM memories
                        WHERE id = $1
                          AND deleted_at IS NULL
                          AND EXISTS (
                              SELECT 1 FROM unnest(tags) t
                              WHERE t LIKE 'claimed-by-%%'
                          )
                        FOR UPDATE
                        """,
                        str(memory_id),
                    )

                if row is None:
                    return None

                # Remove claim tag, restore 'pending'
                new_tags = [t for t in row["tags"] if not t.startswith("claimed-by-")]
                new_tags.append("pending")

                updated = await conn.fetchrow(
                    f"""
                    UPDATE memories
                    SET tags = $1, version = version + 1
                    WHERE id = $2
                    RETURNING {self._FULL_COLUMNS}
                    """,
                    new_tags,
                    str(memory_id),
                )

                if updated is None:
                    return None

                return self._row_to_dict(updated)

    async def delete(
        self,
        memory_id: UUID,
        *,
        ldr_canonical_id: UUID | None = None,
        force_delete_compliance: bool = False,
        organization_id: UUID | str | None = None,
        user_id: UUID | str | None = None,
    ) -> bool:
        """Soft delete a memory by setting deleted_at timestamp.

        Args:
            memory_id: The UUID of the memory to delete.
            ldr_canonical_id: Optional canonical replacement edge target for
                Candidate-C observation rows.
            force_delete_compliance: Whether delete is compliance-required and
                must remain hard-delete even with LDR.

        Returns:
            True if the memory was deleted, False if not found.
        """
        query = """
            UPDATE memories
            SET deleted_at = NOW()
            WHERE id = $1 AND deleted_at IS NULL
            RETURNING id
        """

        async with scoped_acquire_on(
            self.pool, organization_id=organization_id, user_id=user_id) as conn:
            await self._record_ldr_observation(
                source_id=memory_id,
                canonical_id=ldr_canonical_id,
                force_delete_compliance=force_delete_compliance,
                conn=conn,
            )
            result = await conn.fetchrow(query, str(memory_id))

        return result is not None

    async def _record_ldr_observation(
        self,
        *,
        source_id: UUID,
        canonical_id: UUID | None,
        force_delete_compliance: bool,
        conn: asyncpg.Connection,
    ) -> None:
        """Record a Candidate-C LDR observation row before a delete attempt.

        Strictly observation-only. Any error must not affect delete behavior.
        """
        if not shadow_forget_enabled():
            return

        try:
            exists = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1
                    FROM memories
                    WHERE id = $1
                      AND deleted_at IS NULL
                )
                """,
                str(source_id),
            )
            if not exists:
                return

            edges_at_risk = await conn.fetchval(
                """
                SELECT COUNT(*)::BIGINT
                FROM memories
                WHERE deleted_at IS NULL
                  AND id != $1
                  AND $1 = ANY(related_memory_ids)
                """,
                str(source_id),
            )
            signals = {
                "would_demote_source_id": str(source_id),
                "would_link_canonical_id": str(canonical_id) if canonical_id else None,
                "would_break_edges": int(edges_at_risk or 0),
                "force_delete_compliance": force_delete_compliance,
            }
            await conn.execute(
                """
                INSERT INTO memory_shadow_scores (
                    memory_id, strategy, score, shadow_action, signals, computed_at, divergence_tag
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                str(source_id),
                "ldr-obs-v1",
                None,
                "would_demote",
                signals,
                datetime.now(UTC),
                None,
            )
        except Exception:
            logger.warning(
                "LDR observation insert failed for memory delete: source_id=%s",
                source_id,
                exc_info=True,
            )

    async def _diagnose_empty_search(
        self,
        conn: Any,
        *,
        query: str,
        where_clause: str,
        where_params: list[Any],
        vector_arm: bool = False,
    ) -> dict[str, Any]:
        """Explain *why* a text search returned nothing.

        An empty result is ambiguous to a caller: it can mean "no memory holds
        this fact", "your filters excluded everything", or "the query matched
        the corpus but too weakly to pass the term-coverage gate". The last
        case is the dangerous one — it silently reads as "this does not exist".
        This runs one aggregate over the same filtered set and reports which
        situation applies, so tool responses can say so instead of returning a
        bare ``total_count: 0``.
        """
        query_param = len(where_params) + 1
        # NOTE: ``overlaps`` is a reserved word in SQL — the CTE is named
        # ``term_overlap`` to keep this parseable.
        sql = f"""
            WITH search_input AS (
                SELECT
                    tsvector_to_array(
                        to_tsvector('english', ${query_param}::text)
                    ) AS query_terms,
                    COALESCE((
                        SELECT array_agg(DISTINCT core_token.lexeme)
                        FROM (
                            SELECT (token.lexemes)[1] AS lexeme
                            FROM ts_debug('english', ${query_param}::text)
                                 WITH ORDINALITY AS token
                            WHERE cardinality(token.lexemes) > 0
                            ORDER BY token.ordinality
                            LIMIT {int(self.TERM_COVERAGE_CORE_TERMS)}
                        ) AS core_token
                    ), ARRAY[]::text[]) AS core_terms
            ), term_overlap AS (
                SELECT (
                    SELECT COUNT(*)
                    FROM unnest(search_input.query_terms) AS query_term
                    WHERE COALESCE(memories.search_vector, ''::tsvector)
                          @@ plainto_tsquery('english', query_term)
                ) AS overlap,
                (
                    SELECT COUNT(*)
                    FROM unnest(search_input.core_terms) AS core_term
                    WHERE COALESCE(memories.search_vector, ''::tsvector)
                          @@ plainto_tsquery('english', core_term)
                ) AS core_overlap
                FROM memories
                CROSS JOIN search_input
                WHERE {where_clause}
            )
            SELECT COUNT(*) AS filtered_total,
                   COUNT(*) FILTER (WHERE overlap > 0) AS matching_any,
                   COALESCE(MAX(overlap), 0) AS best_overlap,
                   COALESCE(MAX(core_overlap), 0) AS best_core_overlap,
                   (SELECT query_terms FROM search_input) AS query_terms,
                   (SELECT core_terms FROM search_input) AS core_terms
            FROM term_overlap
        """
        try:
            row = await conn.fetchrow(sql, *where_params, query)
        except Exception:
            logger.warning(
                "Empty-search diagnostics failed; omitting match_quality",
                exc_info=True,
            )
            return {}
        if row is None:
            return {}

        try:
            filtered_total = int(row["filtered_total"] or 0)
            matching_any = int(row["matching_any"] or 0)
            best_overlap = int(row["best_overlap"] or 0)
            best_core_overlap = int(row["best_core_overlap"] or 0)
            # Postgres owns the stemming; never re-derive terms in Python or
            # the count could disagree with what the gate actually compared.
            terms = list(row["query_terms"] or [])
            core_terms = list(row["core_terms"] or [])
        except (KeyError, IndexError, TypeError, ValueError):
            # A non-conforming connection (test double) — degrade quietly
            # rather than failing a search that succeeded.
            logger.debug("Empty-search diagnostics row malformed", exc_info=True)
            return {}

        # The gate requires every anchored-core term; the full query's term
        # count is irrelevant beyond that. Postgres computed the core above.
        required_overlap = max(1, len(core_terms))

        if not terms:
            reason = "query_has_no_searchable_terms"
            hint = (
                "The query contains only stop words, so there was nothing to "
                "match. Search with content keywords (nouns, identifiers, tags)."
            )
        elif filtered_total == 0:
            reason = "no_memories_match_filters"
            hint = (
                "No memory matches the non-text filters you passed (type, "
                "tags, username, importance or date range), so the query text "
                "was never evaluated. Widen or drop a filter."
            )
        elif matching_any == 0:
            reason = "no_memory_contains_any_query_term"
            hint = (
                "None of the query terms appear in any accessible memory. This "
                "is a genuine no-match, not a ranking cut. Try different "
                "vocabulary or browse by tag with get_existing_tags."
            )
        elif best_overlap <= 1:
            # Reaching here means the gate required >= 2 terms together (a
            # single-term requirement would have matched), yet no memory shares
            # even two query terms. The handful of single-term hits are
            # incidental word reuse, not a relevant memory the gate suppressed.
            reason = "query_vocabulary_not_in_corpus"
            hint = (
                f"Only {matching_any} memory(ies) contain even one query term, "
                "and none share two of them, so nothing relevant was cut — the "
                "wording simply does not appear in memory. This is a genuine "
                "no-match. Try the vocabulary used when the fact was recorded, "
                "or browse by tag with get_existing_tags."
            )
        elif best_core_overlap < required_overlap:
            reason = "terms_too_scattered"
            hint = (
                f"{matching_any} memory(ies) contain at least one query term, "
                f"but none contain all {required_overlap} core terms together, "
                "so all were cut by the term-coverage gate. Relevant memories "
                "may exist — retry with fewer, more specific keywords."
            )
        else:
            reason = "no_rows_after_scoring"
            hint = (
                "Filtered memories matched the query terms but no row survived "
                "retrieval. Retry with different keywords."
            )

        # When the semantic arm ran, say so: otherwise a zero reads as proof
        # that no paraphrase exists, when in fact the vector pass was also
        # consulted over the same scoped rows and cleared nothing at 0.55.
        if vector_arm:
            hint = (
                f"{hint} The semantic (vector) arm was also evaluated over the "
                "same scoped rows and found no paraphrase match at or above its "
                "length-scaled cosine-similarity floor (0.55 for one- and "
                "two-word queries)."
            )

        return {
            "reason": reason,
            "hint": hint,
            "query_terms": terms,
            "terms_required_together": required_overlap,
            "memories_matching_filters": filtered_total,
            "memories_matching_any_term": matching_any,
            "best_term_overlap": best_overlap,
        }

    async def search(
        self,
        query: str | None = None,
        username: str | None = None,
        type: str | None = None,
        tags: list[str] | None = None,
        importance_min: int | None = None,
        importance_max: int | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        memory_ids: list[UUID] | None = None,
        offset: int = 0,
        limit: int = 5,
        # Access control parameters
        requesting_user_id: UUID | None = None,
        requesting_org_id: UUID | None = None,
        memory_scope: str | None = None,
        accessible_repos: list[str] | None = None,
        vitality_boost: bool | None = None,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        """Search for memories with fuzzy matching and filters.

        If access control parameters are provided, only returns:
        - Memories owned by the requesting user, OR
        - Memories shared within the requesting user's organization

        Args:
            query: Optional fuzzy search query for content.
            username: Optional filter by username.
            type: Optional filter by memory type.
            tags: Optional filter by tags (any may match).
            importance_min: Optional minimum importance.
            importance_max: Optional maximum importance.
            created_after: Optional filter for memories created after this date.
            created_before: Optional filter for memories created before this date.
            memory_ids: Optional filter by specific memory IDs.
            offset: Pagination offset.
            limit: Maximum results to return.
            requesting_user_id: User ID for access control (if provided, enables access control).
            requesting_org_id: Organization ID for access control.
            include_archived: When False (default) and the
                ``LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED`` rollout flag is on,
                memories with ``lifecycle_stage`` in ``('archived', 'forgotten')``
                are excluded via a WHERE-clause addition. When True, archived
                and forgotten memories are returned alongside active ones —
                ``lifecycle_stage`` is already on each result so callers can
                surface the distinction. With the env flag off (default),
                this parameter is accepted but has no effect on the emitted
                SQL — preserving byte-identical baseline behavior.

        Returns:
            Search result with memories, total count, and pagination info.
        """
        limit = max(1, min(limit, 50))
        offset = max(0, offset)
        conditions = ["deleted_at IS NULL"]
        params: list[Any] = []
        param_idx = 1

        # Usage reads are clearance-driven: authorize the pool from the
        # requesting identity (principal mapping handles scoped daemon keys)
        # and keep the org predicate in SQL as defense in depth. No requesting
        # identity → the legacy org-wide management arm (system context).
        usage = None
        if requesting_user_id is not None:
            usage = await self._usage_pool(
                requesting_user_id, requesting_org_id, memory_scope=memory_scope
            )
            conditions.append(f"organization_id = ${param_idx}::uuid")
            params.append(str(requesting_org_id))
            param_idx += 1

        # GitHub repo ACL filter (None means caller is admin/owner — no filter).
        if accessible_repos is not None:
            conditions.append(
                f"(metadata IS NULL "
                f"OR NOT (metadata ? 'repo') "
                f"OR LOWER(metadata->>'repo') = ANY(${param_idx}::text[]))"
            )
            params.append([r.lower() for r in accessible_repos])
            param_idx += 1

        # Build WHERE conditions
        if username is not None:
            conditions.append(f"username = ${param_idx}")
            params.append(username)
            param_idx += 1

        if type is not None:
            conditions.append(f"type = ${param_idx}")
            params.append(type)
            param_idx += 1

        if tags:
            conditions.append(f"tags && ${param_idx}")
            params.append(tags)
            param_idx += 1

        if importance_min is not None:
            conditions.append(f"importance >= ${param_idx}")
            params.append(importance_min)
            param_idx += 1

        if importance_max is not None:
            conditions.append(f"importance <= ${param_idx}")
            params.append(importance_max)
            param_idx += 1

        if created_after is not None:
            conditions.append(f"created_at >= ${param_idx}")
            params.append(created_after)
            param_idx += 1

        if created_before is not None:
            conditions.append(f"created_at <= ${param_idx}")
            params.append(created_before)
            param_idx += 1

        if memory_ids:
            placeholders = ", ".join(f"${i}" for i in range(param_idx, param_idx + len(memory_ids)))
            conditions.append(f"id IN ({placeholders})")
            params.extend(str(uid) for uid in memory_ids)
            param_idx += len(memory_ids)

        # M9 Phase-2: lifecycle exclusion is gated behind a rollout flag so
        # the default emitted SQL stays byte-identical to the pre-M9 baseline
        # until an operator opts in. Only when the flag is ON and the caller
        # did NOT request archived rows do we add the WHERE-clause addition.
        if search_exclude_archived_enabled() and not include_archived:
            conditions.append(
                "(lifecycle_stage IS NULL "
                "OR lifecycle_stage NOT IN ('archived', 'forgotten'))"
            )

        where_clause = " AND ".join(conditions)

        boost_enabled = (
            search_vitality_boost_enabled() if vitality_boost is None else vitality_boost
        )
        boost_alpha = search_vitality_boost_alpha()

        # Snapshot the filter-only parameter list: the diagnostics query below
        # reuses exactly these predicates so its counts describe the same set
        # the search just searched.
        filter_params = list(params)

        # Build the query with hybrid lexical matching.
        if query:
            query_param = param_idx
            params.append(query)
            param_idx += 1

            # Semantic arm. It is enabled ONLY when this statement is already
            # scoped: ``usage`` is an AuthorizedDatabasePool whose query
            # rewrite turns ``FROM memories`` into the caller's clearance-
            # scoped subquery. The vector comparison below therefore runs over
            # exactly the rows the caller may see — never a parallel ranking
            # that Python filters afterwards. An unscoped ``ORDER BY embedding
            # <=> $1 LIMIT n`` (or a first unscoped statement) would let other
            # tenants' rows occupy the candidate window and destroy the
            # caller's recall, not merely leak rows. With no resolvable scope,
            # no encoder, or the flag off, ``vector_arm`` stays False and the
            # emitted SQL is byte-for-byte the pre-vector lexical path.
            if usage is not None:
                vector_literal, vector_model = await _embedding_for_query(query)
            else:
                vector_literal, vector_model = (None, None)
            vector_arm = vector_literal is not None and vector_model is not None
            if vector_arm:
                vector_param = param_idx
                params.append(vector_literal)
                param_idx += 1
                vector_model_param = param_idx
                params.append(vector_model)
                param_idx += 1

            search_input = f"""
                WITH search_input AS (
                    SELECT
                        ${query_param}::text AS query_text,
                        plainto_tsquery('english', ${query_param}) AS all_query,
                        tsvector_to_array(to_tsvector('english', ${query_param})) AS query_terms,
                        to_tsquery(
                            'english',
                            array_to_string(
                                tsvector_to_array(to_tsvector('english', ${query_param})),
                                ' | '
                            )
                        ) AS any_query,
                        (
                            SELECT COALESCE(
                                array_agg(DISTINCT core_token.lexeme),
                                ARRAY[]::text[]
                            )
                            FROM (
                                SELECT (token.lexemes)[1] AS lexeme
                                FROM ts_debug('english', ${query_param})
                                     WITH ORDINALITY AS token
                                WHERE cardinality(token.lexemes) > 0
                                ORDER BY token.ordinality
                                LIMIT {int(self.TERM_COVERAGE_CORE_TERMS)}
                            ) AS core_token
                        ) AS core_terms
                )
            """
            document = "COALESCE(search_vector, ''::tsvector)"
            fuzzy_score = """GREATEST(
                word_similarity(search_input.query_text, content),
                word_similarity(search_input.query_text, array_to_string(tags, ' '))
            )"""
            # Coverage is measured over the anchored core only: a row must hold
            # every core term. Extra query terms may lift ranking (they feed
            # ``any_query``/``all_query``/fuzzy) but never widen admission.
            core_matched_terms = f"""(
                SELECT COUNT(*)
                FROM unnest(search_input.core_terms) AS core_term
                WHERE {document} @@ plainto_tsquery('english', core_term)
            )"""
            core_required = "GREATEST(1, cardinality(search_input.core_terms))"
            relevance_score = f"""(
                0.50 * ts_rank_cd({document}, search_input.any_query, 32)
                + 0.20 * CASE
                    WHEN numnode(search_input.all_query) > 0
                     AND {document} @@ search_input.all_query THEN 1.0 ELSE 0.0
                  END
                + 0.20 * {fuzzy_score}
                + 0.10 * CASE
                    WHEN content ILIKE '%' || search_input.query_text || '%'
                    THEN 1.0 ELSE 0.0
                  END
            )"""
            match_condition = f"""(
                (
                    {core_matched_terms} >= {core_required}
                    AND {relevance_score} >= {float(self.MIN_RELEVANCE_SCORE)}
                )
                OR (
                    cardinality(search_input.query_terms) BETWEEN 1 AND 2
                    AND length(search_input.query_text) <= 32
                    AND {fuzzy_score} >= 0.6
                )
                OR content ILIKE '%' || search_input.query_text || '%'
                OR array_to_string(tags, ' ') ILIKE '%' || search_input.query_text || '%'
            )"""

            if vector_arm:
                vector_distance = f"(embedding <=> ${vector_param}::vector)"
                # COMPOSITE relevance: 0.70 lexical + 0.30 semantic. The
                # lexical term is the expression above, VERBATIM and
                # unretuned. A row with a NULL embedding or one written by a
                # different model falls back to its lexical score unchanged —
                # un-backfilled rows are neutral rather than penalised, and
                # exact-identifier ranking is preserved. ``similarity_score``
                # in the result is this composite, not a trigram similarity.
                score_expr = f"""(
                    CASE
                        WHEN embedding IS NOT NULL
                         AND embedding_model = ${vector_model_param}
                        THEN 0.70 * {relevance_score}
                             + 0.30 * GREATEST(0, 1 - {vector_distance})
                        ELSE {relevance_score}
                    END
                )"""
                # Exactly one extra gate branch admits paraphrase-only hits: a
                # current-model embedding whose cosine similarity clears the
                # length-scaled floor passes even when no query term appears in
                # the row. Damping long queries is what stops a many-concept
                # query's near-centroid embedding from out-admitting a
                # genuinely specific short query. The lexical gate
                # (MIN_RELEVANCE_SCORE and the anchored-core requirement) is
                # untouched.
                vector_admission_floor = f"""LEAST(
                    {float(self.VECTOR_MIN_SIMILARITY_MAX)},
                    {float(self.VECTOR_MIN_SIMILARITY)}
                    + {float(self.VECTOR_MIN_SIMILARITY_STEP)}
                      * {int(max(0, len(query.split()) - 2))}
                )"""
                vector_match = f"""(
                    embedding IS NOT NULL
                    AND embedding_model = ${vector_model_param}
                    AND GREATEST(0, 1 - {vector_distance})
                        >= {vector_admission_floor}
                )"""
                gate = f"({match_condition} OR {vector_match})"
            else:
                score_expr = relevance_score
                gate = match_condition

            if boost_enabled:
                boost_alpha_param = param_idx
                params.append(boost_alpha)
                param_idx += 1
                search_query = search_input + f"""
                    SELECT {self._SEARCH_COLUMNS},
                           {score_expr} AS sim_score,
                           {score_expr} + (${boost_alpha_param}
                             * (COALESCE(vitality_score, 0.5) - 0.5)) AS final_rank
                    FROM memories
                    CROSS JOIN search_input
                    WHERE {where_clause}
                      AND {gate}
                    ORDER BY final_rank DESC, importance DESC, created_at DESC
                    LIMIT ${param_idx} OFFSET ${param_idx + 1}
                """
            else:
                search_query = search_input + f"""
                    SELECT {self._SEARCH_COLUMNS},
                           {score_expr} AS sim_score
                    FROM memories
                    CROSS JOIN search_input
                    WHERE {where_clause}
                      AND {gate}
                    ORDER BY sim_score DESC, importance DESC, created_at DESC
                    LIMIT ${param_idx} OFFSET ${param_idx + 1}
                """

            count_query = search_input + f"""
                SELECT COUNT(*) as total
                FROM memories
                CROSS JOIN search_input
                WHERE {where_clause}
                  AND {gate}
            """
        else:
            search_query = f"""
                SELECT {self._SEARCH_COLUMNS},
                       NULL::float as sim_score
                FROM memories
                WHERE {where_clause}
                ORDER BY importance DESC, created_at DESC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """

            count_query = f"""
                SELECT COUNT(*) as total
                FROM memories
                WHERE {where_clause}
            """

        params.extend([limit, offset])

        # Clearance mode binds the principal's GUCs on the authorized pool;
        # the legacy management arm keeps its tenant GUC binding.
        if usage is not None:
            async with usage.acquire() as conn:
                count_params = params[:-2]  # Exclude limit and offset
                count_row = await conn.fetchrow(count_query, *count_params)
                total_count = count_row["total"] if count_row else 0

                rows = await conn.fetch(search_query, *params)
        else:
            async with scoped_acquire_on(
                self.pool,
                organization_id=requesting_org_id, user_id=requesting_user_id
            ) as conn:
                count_params = params[:-2]  # Exclude limit and offset
                count_row = await conn.fetchrow(count_query, *count_params)
                total_count = count_row["total"] if count_row else 0

                rows = await conn.fetch(search_query, *params)

        memories = [self._row_to_search_dict(row) for row in rows]

        result = {
            "memories": memories,
            "total_count": total_count,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(memories) < total_count,
        }
        # An empty page is reported with its cause so callers can distinguish
        # "no such memory" from "the query matched but was cut for match
        # quality". Only computed when it can be observed: a text query was
        # supplied and this page is genuinely empty at offset 0.
        if query and total_count == 0 and offset == 0 and usage is not None:
            async with usage.acquire() as conn:
                result["match_quality"] = await self._diagnose_empty_search(
                    conn,
                    query=query,
                    where_clause=where_clause,
                    where_params=filter_params,
                    vector_arm=vector_arm,
                )
        elif query and total_count == 0 and offset == 0:
            async with scoped_acquire_on(
                self.pool,
                organization_id=requesting_org_id, user_id=requesting_user_id
            ) as conn:
                result["match_quality"] = await self._diagnose_empty_search(
                    conn,
                    query=query,
                    where_clause=where_clause,
                    where_params=filter_params,
                    vector_arm=vector_arm,
                )
        return result

    async def list_recent_goal_milestones(
        self, *, user_id: str, organization_id: str, limit: int
    ) -> list[asyncpg.Record]:
        """Return recent goal rows with milestone metadata, clearance-driven."""
        usage = await self._usage_pool(UUID(user_id), UUID(organization_id))
        query = """
            SELECT memories.id,
                   COALESCE(memories.content, '') AS title,
                   COALESCE(memories.metadata->>'status', 'active') AS status,
                   CASE
                       WHEN jsonb_typeof(memories.metadata) = 'object'
                            AND jsonb_typeof(memories.metadata->'milestones') = 'array'
                       THEN memories.metadata->'milestones'
                       ELSE '[]'::jsonb
                   END AS milestones
            FROM memories
            WHERE memories.type = 'goal'
              AND memories.deleted_at IS NULL
              AND memories.organization_id = $1::uuid
            ORDER BY COALESCE(memories.updated_at, memories.created_at) DESC
            LIMIT $2
        """
        # Visibility comes entirely from the pool's clearance rewrite; the
        # user_id stays in the principal binding, not the SQL ($1 here is the
        # org predicate).
        async with usage.acquire() as conn:
            return await conn.fetch(query, UUID(organization_id), limit)

    async def list_knowledge_tree(
        self, *, organization_id: str | UUID, user_id: str | UUID
    ) -> list[asyncpg.Record]:
        """Technical memories for the /knowledge tree, clearance-driven.

        Groups (in the route layer) by metadata repo/directory/file. Replaces
        the legacy `user_clause` arm this method never actually had — the
        /knowledge page was 500ing on the missing `user_memory_access_condition`
        reference until this rewrite.
        """
        usage = await self._usage_pool(UUID(user_id), UUID(organization_id))
        query = """
            SELECT m.id, m.type, m.content, m.tags, m.importance,
                   m.metadata->>'repo' AS repo,
                   m.metadata->>'directory' AS directory,
                   m.metadata->>'filename' AS filename,
                   m.created_at, m.updated_at, m.vitality_score,
                   m.lifecycle_stage
            FROM memories m
            WHERE m.deleted_at IS NULL
              AND m.type = 'technical'
              AND COALESCE(m.lifecycle_stage, 'active') IN ('active', 'consolidating')
              AND NOT ('superseded' = ANY(m.tags))
              AND m.organization_id = $1::uuid
        """
        async with usage.acquire() as conn:
            return await conn.fetch(query, str(organization_id))

    async def get_memories_by_ids(
        self,
        memory_ids: list[UUID],
        *,
        requesting_user_id: UUID | None = None,
        requesting_org_id: UUID | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch full memory rows for IDs already filtered by the caller."""
        if not memory_ids:
            return []

        placeholders = ", ".join(f"${idx + 1}" for idx in range(len(memory_ids)))
        query = f"""
            SELECT {self._FULL_COLUMNS}
            FROM memories
            WHERE id IN ({placeholders})
              AND deleted_at IS NULL
        """
        async with scoped_acquire_on(
            self.pool,
            organization_id=requesting_org_id, user_id=requesting_user_id
        ) as conn:
            rows = await conn.fetch(query, *memory_ids)
        return [self._row_to_dict(row) for row in rows]

    async def search_full(
        self,
        query: str,
        username: str | None = None,
        type: str | None = None,
        importance_min: int | None = None,
        importance_max: int | None = None,
        offset: int = 0,
        limit: int = 5,
        # Access control parameters
        requesting_user_id: UUID | None = None,
        requesting_org_id: UUID | None = None,
        memory_scope: str | None = None,
        accessible_repos: list[str] | None = None,
        vitality_boost: bool | None = None,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        """Search across all text fields: content, tags, and metadata.

        This is a broader search that looks at all text in a memory,
        useful when you're not sure which field contains the information.

        If access control parameters are provided, only returns:
        - Memories owned by the requesting user, OR
        - Memories shared within the requesting user's organization

        Args:
            query: Search query to match against content, tags, and metadata.
            username: Optional filter by username.
            type: Optional filter by memory type.
            importance_min: Optional minimum importance.
            importance_max: Optional maximum importance.
            offset: Pagination offset.
            limit: Maximum results to return.
            requesting_user_id: User ID for access control (if provided, enables access control).
            requesting_org_id: Organization ID for access control.
            include_archived: See ``search``. Default-False with the rollout
                flag off is a no-op (preserves baseline SQL); flag-on excludes
                ``archived``/``forgotten`` rows unless explicitly included.

        Returns:
            Search result with memories, total count, and pagination info.
        """
        limit = max(1, min(limit, 50))
        offset = max(0, offset)
        conditions = ["deleted_at IS NULL"]
        params: list[Any] = []
        param_idx = 1

        # Usage reads are clearance-driven: authorize the pool from the
        # requesting identity (principal mapping handles scoped daemon keys)
        # and keep the org predicate in SQL as defense in depth. No requesting
        # identity → the legacy org-wide management arm (system context).
        usage = None
        if requesting_user_id is not None:
            usage = await self._usage_pool(
                requesting_user_id, requesting_org_id, memory_scope=memory_scope
            )
            conditions.append(f"organization_id = ${param_idx}::uuid")
            params.append(str(requesting_org_id))
            param_idx += 1

        # GitHub repo ACL filter (None means caller is admin/owner — no filter).
        if accessible_repos is not None:
            conditions.append(
                f"(metadata IS NULL "
                f"OR NOT (metadata ? 'repo') "
                f"OR LOWER(metadata->>'repo') = ANY(${param_idx}::text[]))"
            )
            params.append([r.lower() for r in accessible_repos])
            param_idx += 1

        if username is not None:
            conditions.append(f"username = ${param_idx}")
            params.append(username)
            param_idx += 1

        if type is not None:
            conditions.append(f"type = ${param_idx}")
            params.append(type)
            param_idx += 1

        if importance_min is not None:
            conditions.append(f"importance >= ${param_idx}")
            params.append(importance_min)
            param_idx += 1

        if importance_max is not None:
            conditions.append(f"importance <= ${param_idx}")
            params.append(importance_max)
            param_idx += 1

        # M9 Phase-2: see ``search`` — gated lifecycle exclusion preserves the
        # pre-M9 SQL baseline until ``LUCENT_SEARCH_EXCLUDE_ARCHIVED_ENABLED``
        # is enabled.
        if search_exclude_archived_enabled() and not include_archived:
            conditions.append(
                "(lifecycle_stage IS NULL "
                "OR lifecycle_stage NOT IN ('archived', 'forgotten'))"
            )

        where_clause = " AND ".join(conditions)

        boost_enabled = (
            search_vitality_boost_enabled() if vitality_boost is None else vitality_boost
        )
        boost_alpha = search_vitality_boost_alpha()

        # See ``search``: the diagnostics query reuses these exact predicates.
        filter_params = list(params)

        # Use the same hybrid retrieval as search(); this endpoint remains a
        # required-query convenience for broad discovery.
        query_param = param_idx
        params.append(query)
        param_idx += 1

        # Semantic arm, identical to ``search``: enabled only when this
        # statement is already clearance-scoped, so the vector comparison runs
        # over the caller's visible rows in the same statement rather than in
        # an unscoped pre-ranking. See ``search`` for why that matters.
        if usage is not None:
            vector_literal, vector_model = await _embedding_for_query(query)
        else:
            vector_literal, vector_model = (None, None)
        vector_arm = vector_literal is not None and vector_model is not None
        if vector_arm:
            vector_param = param_idx
            params.append(vector_literal)
            param_idx += 1
            vector_model_param = param_idx
            params.append(vector_model)
            param_idx += 1

        search_input = f"""
            WITH search_input AS (
                SELECT
                    ${query_param}::text AS query_text,
                    plainto_tsquery('english', ${query_param}) AS all_query,
                    tsvector_to_array(to_tsvector('english', ${query_param})) AS query_terms,
                    to_tsquery(
                        'english',
                        array_to_string(
                            tsvector_to_array(to_tsvector('english', ${query_param})),
                            ' | '
                        )
                    ) AS any_query,
                    (
                        SELECT COALESCE(
                            array_agg(DISTINCT core_token.lexeme),
                            ARRAY[]::text[]
                        )
                        FROM (
                            SELECT (token.lexemes)[1] AS lexeme
                            FROM ts_debug('english', ${query_param})
                                 WITH ORDINALITY AS token
                            WHERE cardinality(token.lexemes) > 0
                            ORDER BY token.ordinality
                            LIMIT {int(self.TERM_COVERAGE_CORE_TERMS)}
                        ) AS core_token
                    ) AS core_terms
            )
        """
        document = "COALESCE(search_vector, ''::tsvector)"
        fuzzy_score = """GREATEST(
            word_similarity(search_input.query_text, content),
            word_similarity(search_input.query_text, array_to_string(tags, ' '))
        )"""
        # Anchored-core coverage; see ``search`` for the monotonicity rationale.
        core_matched_terms = f"""(
            SELECT COUNT(*)
            FROM unnest(search_input.core_terms) AS core_term
            WHERE {document} @@ plainto_tsquery('english', core_term)
        )"""
        core_required = "GREATEST(1, cardinality(search_input.core_terms))"
        relevance_score = f"""(
            0.50 * ts_rank_cd({document}, search_input.any_query, 32)
            + 0.20 * CASE
                WHEN numnode(search_input.all_query) > 0
                 AND {document} @@ search_input.all_query THEN 1.0 ELSE 0.0
              END
            + 0.20 * {fuzzy_score}
            + 0.10 * CASE
                WHEN content ILIKE '%' || search_input.query_text || '%'
                THEN 1.0 ELSE 0.0
              END
        )"""
        match_condition = f"""(
            (
                {core_matched_terms} >= {core_required}
                AND {relevance_score} >= {float(self.MIN_RELEVANCE_SCORE)}
            )
            OR (
                cardinality(search_input.query_terms) BETWEEN 1 AND 2
                AND length(search_input.query_text) <= 32
                AND {fuzzy_score} >= 0.6
            )
            OR content ILIKE '%' || search_input.query_text || '%'
            OR array_to_string(tags, ' ') ILIKE '%' || search_input.query_text || '%'
        )"""

        if vector_arm:
            vector_distance = f"(embedding <=> ${vector_param}::vector)"
            # COMPOSITE relevance (0.70 lexical + 0.30 semantic); see
            # ``search`` for the fallback contract and index-scope rationale.
            score_expr = f"""(
                CASE
                    WHEN embedding IS NOT NULL
                     AND embedding_model = ${vector_model_param}
                    THEN 0.70 * {relevance_score}
                         + 0.30 * GREATEST(0, 1 - {vector_distance})
                    ELSE {relevance_score}
                END
            )"""
            # Length-scaled similarity floor; see ``search`` for why long
            # queries are damped rather than admitted at the base 0.55.
            vector_admission_floor = f"""LEAST(
                {float(self.VECTOR_MIN_SIMILARITY_MAX)},
                {float(self.VECTOR_MIN_SIMILARITY)}
                + {float(self.VECTOR_MIN_SIMILARITY_STEP)}
                  * {int(max(0, len(query.split()) - 2))}
            )"""
            vector_match = f"""(
                embedding IS NOT NULL
                AND embedding_model = ${vector_model_param}
                AND GREATEST(0, 1 - {vector_distance})
                    >= {vector_admission_floor}
            )"""
            gate = f"({match_condition} OR {vector_match})"
        else:
            score_expr = relevance_score
            gate = match_condition

        if boost_enabled:
            boost_alpha_param = param_idx
            params.append(boost_alpha)
            param_idx += 1
            search_query = search_input + f"""
                SELECT {self._SEARCH_COLUMNS},
                       {score_expr} AS sim_score,
                       {score_expr} + (${boost_alpha_param}
                         * (COALESCE(vitality_score, 0.5) - 0.5)) AS final_rank
                FROM memories
                CROSS JOIN search_input
                WHERE {where_clause}
                  AND {gate}
                ORDER BY final_rank DESC, importance DESC, created_at DESC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
        else:
            search_query = search_input + f"""
                SELECT {self._SEARCH_COLUMNS},
                       {score_expr} AS sim_score
                FROM memories
                CROSS JOIN search_input
                WHERE {where_clause}
                  AND {gate}
                ORDER BY sim_score DESC, importance DESC, created_at DESC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """

        count_query = search_input + f"""
            SELECT COUNT(*) as total
            FROM memories
            CROSS JOIN search_input
            WHERE {where_clause}
              AND {gate}
        """

        params.extend([limit, offset])

        # Clearance mode binds the principal's GUCs on the authorized pool;
        # the legacy management arm keeps its tenant GUC binding.
        if usage is not None:
            async with usage.acquire() as conn:
                count_params = params[:-2]
                count_row = await conn.fetchrow(count_query, *count_params)
                total_count = count_row["total"] if count_row else 0

                rows = await conn.fetch(search_query, *params)
        else:
            async with scoped_acquire_on(
                self.pool,
                organization_id=requesting_org_id, user_id=requesting_user_id
            ) as conn:
                count_params = params[:-2]
                count_row = await conn.fetchrow(count_query, *count_params)
                total_count = count_row["total"] if count_row else 0

                rows = await conn.fetch(search_query, *params)

        memories = [self._row_to_search_dict(row) for row in rows]

        result = {
            "memories": memories,
            "total_count": total_count,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(memories) < total_count,
        }
        # See ``search``: explain an empty result rather than returning a bare
        # ``total_count: 0`` that reads as "this memory does not exist".
        if total_count == 0 and offset == 0:
            if usage is not None:
                async with usage.acquire() as conn:
                    result["match_quality"] = await self._diagnose_empty_search(
                        conn,
                        query=query,
                        where_clause=where_clause,
                        where_params=filter_params,
                        vector_arm=vector_arm,
                    )
            else:
                async with scoped_acquire_on(
                    self.pool,
                    organization_id=requesting_org_id, user_id=requesting_user_id
                ) as conn:
                    result["match_quality"] = await self._diagnose_empty_search(
                        conn,
                        query=query,
                        where_clause=where_clause,
                        where_params=filter_params,
                        vector_arm=vector_arm,
                    )
        return result

    async def get_existing_tags(
        self,
        username: str | None = None,
        type: str | None = None,
        limit: int = 50,
        # Access control parameters
        requesting_user_id: UUID | None = None,
        requesting_org_id: UUID | None = None,
        accessible_repos: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Get existing tags with usage counts.

        Args:
            username: Optional filter by username.
            type: Optional filter by memory type.
            limit: Maximum number of tags to return (default 50).
            requesting_user_id: User ID for access control (if provided, enables access control).
            requesting_org_id: Organization ID for access control.
            accessible_repos: Optional GitHub repo allowlist (lowercased). When
                provided, tag counts only include memories whose
                ``metadata.repo`` is null/missing or appears in this list.
                Pass ``None`` to skip the filter (admin/owner).

        Returns:
            List of {tag, count} sorted by count descending.
        """
        conditions = ["deleted_at IS NULL"]
        params: list[Any] = []
        param_idx = 1

        # Clearance-driven usage read; no requesting identity → the legacy
        # org-wide management arm (system context).
        usage = None
        if requesting_user_id is not None:
            usage = await self._usage_pool(requesting_user_id, requesting_org_id)
            conditions.append(f"organization_id = ${param_idx}::uuid")
            params.append(str(requesting_org_id))
            param_idx += 1

        if accessible_repos is not None:
            conditions.append(
                f"(metadata IS NULL "
                f"OR NOT (metadata ? 'repo') "
                f"OR LOWER(metadata->>'repo') = ANY(${param_idx}::text[]))"
            )
            params.append([r.lower() for r in accessible_repos])
            param_idx += 1

        if username is not None:
            conditions.append(f"username = ${param_idx}")
            params.append(username)
            param_idx += 1

        if type is not None:
            conditions.append(f"type = ${param_idx}")
            params.append(type)
            param_idx += 1

        where_clause = " AND ".join(conditions)

        query = f"""
            SELECT tag, COUNT(*) as count
            FROM memories, UNNEST(tags) as tag
            WHERE {where_clause}
            GROUP BY tag
            ORDER BY count DESC, tag ASC
            LIMIT ${param_idx}
        """
        params.append(limit)

        if usage is not None:
            async with usage.acquire() as conn:
                rows = await conn.fetch(query, *params)
        else:
            async with scoped_acquire_on(
                self.pool,
                organization_id=requesting_org_id, user_id=requesting_user_id
            ) as conn:
                rows = await conn.fetch(query, *params)

        return [{"tag": row["tag"], "count": row["count"]} for row in rows]

    async def get_tag_suggestions(
        self,
        query: str,
        username: str | None = None,
        limit: int = 10,
        # Access control parameters
        requesting_user_id: UUID | None = None,
        requesting_org_id: UUID | None = None,
        accessible_repos: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Get tag suggestions based on fuzzy matching.

        Args:
            query: The partial tag to search for.
            username: Optional filter by username.
            limit: Maximum number of suggestions (default 10).
            requesting_user_id: User ID for access control (if provided, enables access control).
            requesting_org_id: Organization ID for access control.
            accessible_repos: Optional GitHub repo allowlist; see ``get_existing_tags``.

        Returns:
            List of {tag, count, similarity} sorted by similarity descending.
        """
        conditions = ["deleted_at IS NULL"]
        params: list[Any] = []
        param_idx = 1

        # Clearance-driven usage read; no requesting identity → the legacy
        # org-wide management arm (system context).
        usage = None
        if requesting_user_id is not None:
            usage = await self._usage_pool(requesting_user_id, requesting_org_id)
            conditions.append(f"organization_id = ${param_idx}::uuid")
            params.append(str(requesting_org_id))
            param_idx += 1

        if accessible_repos is not None:
            conditions.append(
                f"(metadata IS NULL "
                f"OR NOT (metadata ? 'repo') "
                f"OR LOWER(metadata->>'repo') = ANY(${param_idx}::text[]))"
            )
            params.append([r.lower() for r in accessible_repos])
            param_idx += 1

        if username is not None:
            conditions.append(f"username = ${param_idx}")
            params.append(username)
            param_idx += 1

        where_clause = " AND ".join(conditions)
        query_param = param_idx
        params.append(query.lower())
        param_idx += 1

        # Use trigram similarity for fuzzy matching on tags
        sql = f"""
            SELECT tag, COUNT(*) as count, similarity(tag, ${query_param}) as sim
            FROM memories, UNNEST(tags) as tag
            WHERE {where_clause}
              AND (tag % ${query_param} OR tag ILIKE '%' || ${query_param} || '%')
            GROUP BY tag
            ORDER BY sim DESC, count DESC, tag ASC
            LIMIT ${param_idx}
        """
        params.append(limit)

        if usage is not None:
            async with usage.acquire() as conn:
                rows = await conn.fetch(sql, *params)
        else:
            async with scoped_acquire_on(
                self.pool,
                organization_id=requesting_org_id, user_id=requesting_user_id
            ) as conn:
                rows = await conn.fetch(sql, *params)

        return [
            {"tag": row["tag"], "count": row["count"], "similarity": row["sim"]} for row in rows
        ]

    async def export(
        self,
        type: str | None = None,
        tags: list[str] | None = None,
        importance_min: int | None = None,
        importance_max: int | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        requesting_user_id: UUID | None = None,
        requesting_org_id: UUID | None = None,
        memory_scope: str | None = None,
    ) -> list[dict[str, Any]]:
        """Export memories with full content and metadata.

        Returns all matching memories without truncation or pagination limits.
        Access-controlled: only returns memories the user owns or that are
        shared within their organization.

        Args:
            type: Optional filter by memory type.
            tags: Optional filter by tags (any match — a memory is returned when
                its tags overlap the given list, i.e. OR semantics). This matches
                ``search_memories`` tag filtering.
            importance_min: Optional minimum importance.
            importance_max: Optional maximum importance.
            created_after: Filter memories created after this date.
            created_before: Filter memories created before this date.
            requesting_user_id: User ID for access control.
            requesting_org_id: Organization ID for access control.

        Returns:
            List of full memory records.
        """
        conditions = ["deleted_at IS NULL"]
        params: list[Any] = []
        param_idx = 1

        # Clearance-driven usage read; no requesting identity → the legacy
        # org-wide management arm (system context).
        usage = None
        if requesting_user_id is not None:
            usage = await self._usage_pool(
                requesting_user_id, requesting_org_id, memory_scope=memory_scope
            )
            conditions.append(f"organization_id = ${param_idx}::uuid")
            params.append(str(requesting_org_id))
            param_idx += 1

        if type is not None:
            conditions.append(f"type = ${param_idx}")
            params.append(type)
            param_idx += 1

        if tags:
            # ``&&`` is array overlap (any-match / OR), matching search_memories.
            conditions.append(f"tags && ${param_idx}")
            params.append(tags)
            param_idx += 1

        if importance_min is not None:
            conditions.append(f"importance >= ${param_idx}")
            params.append(importance_min)
            param_idx += 1

        if importance_max is not None:
            conditions.append(f"importance <= ${param_idx}")
            params.append(importance_max)
            param_idx += 1

        if created_after is not None:
            conditions.append(f"created_at >= ${param_idx}")
            params.append(created_after)
            param_idx += 1

        if created_before is not None:
            conditions.append(f"created_at <= ${param_idx}")
            params.append(created_before)
            param_idx += 1

        where_clause = " AND ".join(conditions)

        query = f"""
            SELECT {self._FULL_COLUMNS}
            FROM memories
            WHERE {where_clause}
            ORDER BY created_at ASC
        """

        if usage is not None:
            async with usage.acquire() as conn:
                rows = await conn.fetch(query, *params)
        else:
            async with scoped_acquire_on(
                self.pool,
                organization_id=requesting_org_id, user_id=requesting_user_id
            ) as conn:
                rows = await conn.fetch(query, *params)

        return [self._row_to_dict(row) for row in rows]

    async def import_memories(
        self,
        memories: list[dict[str, Any]],
        requesting_user_id: UUID,
        requesting_org_id: UUID | None = None,
        requesting_username: str | None = None,
    ) -> dict[str, Any]:
        """Import memories from an export payload.

        Deduplicates by content hash (content + type + username). Skips
        memories whose content already exists for this user. Preserves
        original timestamps when provided.

        Args:
            memories: List of memory dicts (matching export MemoryResponse format).
            requesting_user_id: The authenticated user's ID — all imports are owned by this user.
            requesting_org_id: The authenticated user's organization ID.
            requesting_username: Legacy fallback claim. Imported attribution is
                always the requesting user's resolved identity; this argument
                cannot attribute a row to anyone else.

        Returns:
            Dict with imported, skipped, and errors counts plus error details.
        """
        import hashlib

        valid_types = {"experience", "technical", "procedural", "goal", "individual"}
        imported = 0
        skipped = 0
        errors: list[dict[str, str]] = []

        # Imports are owned by the requesting user (docstring above), so the
        # attribution of every imported row is that user's resolved identity.
        # Imported payloads are untrusted input and cannot carry attribution.
        resolved_username = await resolve_memory_username(
            self.pool, requesting_user_id
        )

        async with scoped_acquire_on(
            self.pool, organization_id=requesting_org_id, user_id=requesting_user_id) as conn:
            # Build set of existing content hashes for this user
            existing_rows = await conn.fetch(
                "SELECT md5(content || type || username) AS hash FROM memories "
                "WHERE user_id = $1 AND deleted_at IS NULL",
                str(requesting_user_id),
            )
            existing_hashes: set[str] = {r["hash"] for r in existing_rows}

            for idx, mem in enumerate(memories):
                try:
                    # --- Validate required fields ---
                    content = mem.get("content")
                    mem_type = mem.get("type")
                    if not content or not isinstance(content, str) or not content.strip():
                        errors.append({"index": str(idx), "error": "Missing or empty content"})
                        continue
                    if mem_type not in valid_types:
                        errors.append({"index": str(idx), "error": f"Invalid type: {mem_type}"})
                        continue
                    try:
                        validate_memory_content_size(mem_type, content)
                    except ValueError as exc:
                        errors.append({"index": str(idx), "error": str(exc)})
                        continue

                    username = _coerce_memory_username(
                        mem.get("username") or requesting_username,
                        resolved_username,
                    )
                    importance = mem.get("importance", 5)
                    if not isinstance(importance, int) or importance < 1 or importance > 10:
                        importance = 5
                    tags = mem.get("tags") or []
                    if not isinstance(tags, list):
                        tags = []
                    tags = [str(t).lower().strip() for t in tags if t]
                    metadata = mem.get("metadata") or {}
                    if not isinstance(metadata, dict):
                        metadata = {}
                    related_ids = [str(uid) for uid in (mem.get("related_memory_ids") or [])]

                    # --- Dedup check ---
                    content_hash = hashlib.md5((content + mem_type + username).encode()).hexdigest()
                    if content_hash in existing_hashes:
                        skipped += 1
                        continue

                    # --- Preserve timestamps if provided ---
                    created_at = None
                    updated_at = None
                    if mem.get("created_at"):
                        try:
                            created_at = (
                                mem["created_at"]
                                if isinstance(mem["created_at"], datetime)
                                else datetime.fromisoformat(str(mem["created_at"]))
                            )
                        except (ValueError, TypeError):
                            created_at = None
                    if mem.get("updated_at"):
                        try:
                            updated_at = (
                                mem["updated_at"]
                                if isinstance(mem["updated_at"], datetime)
                                else datetime.fromisoformat(str(mem["updated_at"]))
                            )
                        except (ValueError, TypeError):
                            updated_at = None

                    if created_at and updated_at:
                        query = f"""
                            INSERT INTO memories
                                (username, type, content, tags, importance,
                                 related_memory_ids, metadata, user_id, organization_id,
                                 created_at, updated_at)
                            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                            RETURNING {self._FULL_COLUMNS}
                        """
                        await conn.fetchrow(
                            query,
                            username,
                            mem_type,
                            content,
                            tags,
                            importance,
                            related_ids,
                            metadata,
                            str(requesting_user_id),
                            str(requesting_org_id) if requesting_org_id else None,
                            created_at,
                            updated_at,
                        )
                    else:
                        query = f"""
                            INSERT INTO memories
                                (username, type, content, tags, importance,
                                 related_memory_ids, metadata, user_id, organization_id)
                            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                            RETURNING {self._FULL_COLUMNS}
                        """
                        await conn.fetchrow(
                            query,
                            username,
                            mem_type,
                            content,
                            tags,
                            importance,
                            related_ids,
                            metadata,
                            str(requesting_user_id),
                            str(requesting_org_id) if requesting_org_id else None,
                        )

                    existing_hashes.add(content_hash)
                    imported += 1

                except Exception as e:
                    logger.error("Failed to import memory at index %d", idx, exc_info=e)
                    errors.append({"index": str(idx), "error": str(e)})

        return {
            "imported": imported,
            "skipped": skipped,
            "errors": errors,
            "total": len(memories),
        }

    async def compute_vitality_scores(
        self,
        batch_size: int = 500,
        *,
        organization_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute and persist vitality scores for all non-deleted, non-forgotten memories."""
        from lucent.memory.decay import DecayConfig, MemoryDecayInput, compute_memory_vitality

        cfg = DecayConfig.from_env()
        now = datetime.now(UTC)
        processed = 0
        updated = 0
        stage_transitions = 0
        offset = 0

        while True:
            org_condition = ""
            params: list[Any] = [batch_size, offset]
            if organization_id:
                org_condition = "AND organization_id = $3::uuid"
                params.append(organization_id)

            async with scoped_acquire_on(
                self.pool, organization_id=organization_id) as conn:
                rows = await conn.fetch(
                    f"""
                    SELECT {self._FULL_COLUMNS}
                    FROM memories
                    WHERE deleted_at IS NULL
                      AND lifecycle_stage != 'forgotten'
                      {org_condition}
                    ORDER BY created_at ASC
                    LIMIT $1 OFFSET $2
                    """,
                    *params,
                )

            if not rows:
                break

            memory_dicts = [self._row_to_dict(row) for row in rows]
            memory_ids = [item["id"] for item in memory_dicts]
            access_counts = await self._get_access_counts_last_n_days(
                memory_ids, days=90, now=now,
                organization_id=str(organization_id) if organization_id else None,
            )
            frequency_baseline = self._compute_p75_baseline(
                counts=[access_counts.get(memory_id, 0) for memory_id in memory_ids],
                default=cfg.frequency_baseline,
            )

            for mem in memory_dicts:
                profile = MemoryDecayInput(
                    memory_id=mem["id"],
                    memory_type=mem["type"],
                    importance=mem["importance"],
                    created_at=self._utc(mem["created_at"]),
                    updated_at=self._utc(mem["updated_at"]),
                    last_accessed_at=self._utc(mem["last_accessed_at"])
                    if mem.get("last_accessed_at")
                    else None,
                    access_count=access_counts.get(mem["id"], 0),
                    tags=mem.get("tags") or [],
                    metadata=mem.get("metadata") or {},
                )
                score_result = compute_memory_vitality(
                    profile,
                    config=cfg,
                    now=now,
                    frequency_baseline=frequency_baseline,
                )
                computed_stage = self._map_action_to_lifecycle_stage(score_result.action)

                async with scoped_acquire_on(
                    self.pool, organization_id=organization_id) as conn:
                    await conn.execute(
                        """
                        UPDATE memories
                        SET vitality_score = $2,
                            vitality_computed_at = NOW(),
                            lifecycle_stage = $3
                        WHERE id = $1
                          AND deleted_at IS NULL
                        """,
                        str(mem["id"]),
                        score_result.score,
                        computed_stage,
                    )

                processed += 1
                updated += 1
                if (mem.get("lifecycle_stage") or "active") != computed_stage:
                    stage_transitions += 1

            offset += batch_size

        return {
            "processed": processed,
            "updated": updated,
            "stage_transitions": stage_transitions,
            "computed_at": now,
        }

    async def compute_shadow_forget_scores(
        self,
        *,
        strategy: str = "gcp-v1",
        batch_size: int = 500,
        organization_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute Candidate-A shadow scores and write sidecar rows only."""
        from lucent.memory.decay import (
            GcpConfig,
            GraphConnectednessInput,
            compute_graph_connectedness,
        )

        if not shadow_forget_enabled():
            return {
                "enabled": False,
                "strategy": strategy,
                "processed": 0,
                "inserted": 0,
                "computed_at": datetime.now(UTC),
                "comparison_metrics": {},
                "duration_seconds": 0.0,
            }
        if strategy != "gcp-v1":
            raise ValueError("Unsupported shadow strategy. Supported: gcp-v1")

        started = monotonic()
        now = datetime.now(UTC)
        processed = 0
        inserted = 0
        offset = 0
        cfg = GcpConfig()

        while True:
            async with scoped_acquire_on(
                self.pool, organization_id=organization_id) as conn:
                rows = await conn.fetch(
                    f"""
                    SELECT {self._FULL_COLUMNS}
                    FROM memories
                    WHERE deleted_at IS NULL
                      AND lifecycle_stage != 'forgotten'
                                            AND ($3::uuid IS NULL OR organization_id = $3::uuid)
                    ORDER BY created_at ASC
                    LIMIT $1 OFFSET $2
                    """,
                    batch_size,
                    offset,
                                        organization_id,
                )
            if not rows:
                break

            memory_dicts = [self._row_to_dict(row) for row in rows]
            memory_ids = [item["id"] for item in memory_dicts]
            graph_signals = await self._get_graph_connectedness_signals(
                memory_ids=memory_ids,
                now=now,
                organization_id=str(organization_id) if organization_id else None,
            )

            async with scoped_acquire_on(
                self.pool, organization_id=organization_id) as conn:
                for mem in memory_dicts:
                    signals = graph_signals.get(mem["id"], {})
                    signals["out_degree"] = len(mem.get("related_memory_ids") or [])
                    created_at = self._utc(mem["created_at"])
                    age_days = max(0, (now - created_at).days)
                    profile = GraphConnectednessInput(
                        memory_id=mem["id"],
                        importance=int(mem["importance"]),
                        age_days=age_days,
                        in_degree=int(signals.get("in_degree", 0)),
                        out_degree=int(signals.get("out_degree", 0)),
                        active_request_links=int(signals.get("active_request_links", 0)),
                        version_depth=max(1, int(mem.get("version", 1))),
                        distinct_readers_90d=int(signals.get("distinct_readers_90d", 0)),
                        tags=mem.get("tags") or [],
                        metadata=mem.get("metadata") or {},
                    )
                    gcp_result = compute_graph_connectedness(profile, config=cfg)
                    divergence = self._classify_shadow_divergence(
                        shadow_action=gcp_result.action,
                        lifecycle_stage=mem.get("lifecycle_stage"),
                    )

                    await conn.execute(
                        """
                        INSERT INTO memory_shadow_scores (
                            memory_id, strategy, score, shadow_action,
                            signals, computed_at, divergence_tag
                        )
                        VALUES ($1, $2, $3, $4, $5, $6, $7)
                        """,
                        str(mem["id"]),
                        strategy,
                        gcp_result.score,
                        gcp_result.action,
                        gcp_result.signals,
                        now,
                        divergence,
                    )
                    processed += 1
                    inserted += 1

            offset += batch_size

        comparison = await self.get_shadow_forget_comparison(
            strategy=strategy,
            window_hours=168,
            limit=100,
            organization_id=organization_id,
        )
        duration_seconds = monotonic() - started
        self._emit_shadow_forget_metrics(
            strategy=strategy,
            comparison=comparison,
            duration_seconds=duration_seconds,
        )

        return {
            "enabled": True,
            "strategy": strategy,
            "processed": processed,
            "inserted": inserted,
            "computed_at": now,
            "comparison_metrics": comparison.get("metrics", {}),
            "duration_seconds": duration_seconds,
        }

    async def get_shadow_forget_comparison(
        self,
        *,
        strategy: str = "gcp-v1",
        window_hours: int = 168,
        limit: int = 100,
        organization_id: str | None = None,
    ) -> dict[str, Any]:
        """Return aggregate shadow-vs-vitality comparison statistics."""
        if strategy != "gcp-v1":
            raise ValueError("Unsupported shadow strategy. Supported: gcp-v1")

        window_hours = max(1, min(window_hours, 24 * 30))
        limit = max(1, min(limit, 500))
        cutoff = datetime.now(UTC) - timedelta(hours=window_hours)

        async with scoped_acquire_on(
            self.pool, organization_id=organization_id) as conn:
            latest_rows = await conn.fetch(
                """
                SELECT DISTINCT ON (ms.memory_id)
                       ms.memory_id,
                       ms.score,
                       ms.shadow_action,
                       ms.divergence_tag,
                       ms.signals,
                       ms.computed_at,
                       m.lifecycle_stage,
                       m.vitality_score
                FROM memory_shadow_scores ms
                JOIN memories m ON m.id = ms.memory_id
                WHERE ms.strategy = $1
                  AND ms.computed_at >= $2
                  AND m.deleted_at IS NULL
                                    AND ($3::uuid IS NULL OR m.organization_id = $3::uuid)
                ORDER BY ms.memory_id, ms.computed_at DESC
                """,
                strategy,
                cutoff,
                                organization_id,
            )
            ldr_rows = await conn.fetch(
                """
                                SELECT ms.signals
                                FROM memory_shadow_scores ms
                                JOIN memories m ON m.id = ms.memory_id
                                WHERE ms.strategy = 'ldr-obs-v1'
                                    AND ms.computed_at >= $1
                                    AND ($2::uuid IS NULL OR m.organization_id = $2::uuid)
                """,
                cutoff,
                                organization_id,
            )

        latest = [dict(row) for row in latest_rows]
        total = len(latest)
        k = max(1, ceil(total * 0.01)) if total else 0

        vitality_top = sorted(
            [row for row in latest if row.get("vitality_score") is not None],
            key=lambda row: (float(row["vitality_score"]), str(row["memory_id"])),
        )[:k]
        gcp_top = sorted(
            [row for row in latest if row.get("shadow_action") == "forgetting_candidate"],
            key=lambda row: (float(row.get("score") or 0.0), str(row["memory_id"])),
        )[:k]

        vitality_ids = {str(row["memory_id"]) for row in vitality_top}
        gcp_ids = {str(row["memory_id"]) for row in gcp_top}
        agreement_n = len(vitality_ids & gcp_ids)
        top_k_agreement = (agreement_n / k) if k else 1.0

        orphan_reclaims = [
            row
            for row in latest
            if row.get("shadow_action") == "forgetting_candidate"
            and str(row.get("lifecycle_stage") or "active") == "active"
        ]
        orphan_n = len(orphan_reclaims)
        orphan_reclaim_rate = (
            orphan_n
            / max(
                1,
                sum(
                    1
                    for row in latest
                    if row.get("shadow_action") == "forgetting_candidate"
                ),
            )
        )
        orphan_avg_in_degree = (
            sum(int((row.get("signals") or {}).get("in_degree", 0)) for row in orphan_reclaims)
            / orphan_n
            if orphan_n
            else 0.0
        )

        load_bearing = [
            row
            for row in latest
            if int((row.get("signals") or {}).get("in_degree", 0)) >= 5
            or int((row.get("signals") or {}).get("active_request_links", 0)) >= 1
        ]
        load_bearing_archived = [
            row
            for row in load_bearing
            if str(row.get("lifecycle_stage") or "") in {"consolidating", "archived"}
        ]
        load_bearing_protection_rate = (
            len(load_bearing_archived) / len(load_bearing) if load_bearing else 0.0
        )

        ldr_edges_values = [
            int(((row["signals"] or {}).get("would_break_edges", 0)))
            for row in ldr_rows
        ]
        ldr_edges_sum = int(sum(ldr_edges_values))
        ldr_edges_mean = (ldr_edges_sum / len(ldr_edges_values)) if ldr_edges_values else 0.0
        ldr_edges_max = max(ldr_edges_values) if ldr_edges_values else 0

        disagreements = [
            row
            for row in latest
            if row.get("divergence_tag")
            in {"gcp-protects-vitality-archives", "gcp-forgets-vitality-keeps"}
        ]
        top_disagreements = sorted(
            disagreements,
            key=lambda row: abs(float(row.get("score") or 0.0)),
            reverse=True,
        )[:limit]

        return {
            "strategy": strategy,
            "window_hours": window_hours,
            "sample_size": total,
            "k": k,
            "metrics": {
                "top_k_agreement": top_k_agreement,
                "orphan_reclaim_rate": orphan_reclaim_rate,
                "orphan_reclaim_count": orphan_n,
                "orphan_reclaim_avg_in_degree": orphan_avg_in_degree,
                "load_bearing_protection_rate": load_bearing_protection_rate,
                "load_bearing_total": len(load_bearing),
                "ldr_edges_at_risk_sum": ldr_edges_sum,
                "ldr_edges_at_risk_mean": ldr_edges_mean,
                "ldr_edges_at_risk_max": ldr_edges_max,
            },
            "divergence_counts": {
                "agree": sum(1 for row in latest if row.get("divergence_tag") == "agree"),
                "gcp-protects-vitality-archives": sum(
                    1
                    for row in latest
                    if row.get("divergence_tag") == "gcp-protects-vitality-archives"
                ),
                "gcp-forgets-vitality-keeps": sum(
                    1
                    for row in latest
                    if row.get("divergence_tag") == "gcp-forgets-vitality-keeps"
                ),
            },
            "top_disagreements": [
                {
                    "memory_id": str(row["memory_id"]),
                    "score": float(row.get("score") or 0.0),
                    "shadow_action": row.get("shadow_action"),
                    "lifecycle_stage": row.get("lifecycle_stage"),
                    "divergence_tag": row.get("divergence_tag"),
                    "signals": row.get("signals") or {},
                    "computed_at": row["computed_at"],
                }
                for row in top_disagreements
            ],
        }

    async def _get_graph_connectedness_signals(
        self,
        *,
        memory_ids: list[UUID],
        now: datetime,
        organization_id: str | None = None,
    ) -> dict[UUID, dict[str, int]]:
        """Collect graph and usage signals for Candidate-A scoring."""
        if not memory_ids:
            return {}

        cutoff = now - timedelta(days=90)

        # Bind the vitality-scorer's org so the signal reads see the same
        # tenant slice the candidate query did (fail-closed empty otherwise).
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id) as conn:
            in_degree_rows = await conn.fetch(
                """
                SELECT rel_id::uuid AS memory_id, COUNT(*)::BIGINT AS in_degree
                FROM memories m,
                     unnest(m.related_memory_ids) AS rel_id
                WHERE m.deleted_at IS NULL
                  AND rel_id = ANY($1::uuid[])
                GROUP BY rel_id
                """,
                memory_ids,
            )
            request_rows = await conn.fetch(
                """
                SELECT rm.memory_id, COUNT(*)::BIGINT AS active_request_links
                FROM request_memories rm
                JOIN requests r ON r.id = rm.request_id
                WHERE rm.memory_id = ANY($1::uuid[])
                  AND r.status = ANY($2::text[])
                GROUP BY rm.memory_id
                """,
                memory_ids,
                list(self._ACTIVE_REQUEST_STATUSES),
            )
            reader_rows = await conn.fetch(
                """
                SELECT memory_id, COUNT(DISTINCT user_id)::BIGINT AS distinct_readers_90d
                FROM memory_access_log
                WHERE memory_id = ANY($1::uuid[])
                  AND user_id IS NOT NULL
                  AND accessed_at >= $2
                GROUP BY memory_id
                """,
                memory_ids,
                cutoff,
            )

        in_degree = {UUID(str(row["memory_id"])): int(row["in_degree"]) for row in in_degree_rows}
        active_links = {
            UUID(str(row["memory_id"])): int(row["active_request_links"]) for row in request_rows
        }
        readers = {
            UUID(str(row["memory_id"])): int(row["distinct_readers_90d"]) for row in reader_rows
        }

        return {
            memory_id: {
                "in_degree": in_degree.get(memory_id, 0),
                "out_degree": 0,
                "active_request_links": active_links.get(memory_id, 0),
                "distinct_readers_90d": readers.get(memory_id, 0),
            }
            for memory_id in memory_ids
        }

    def _classify_shadow_divergence(
        self,
        *,
        shadow_action: str,
        lifecycle_stage: str | None,
    ) -> str:
        """Classify agreement/divergence tag versus current vitality lifecycle stage."""
        stage = str(lifecycle_stage or "active")
        vitality_archives = stage in {"consolidating", "archived"}
        shadow_forgets = shadow_action == "forgetting_candidate"

        if not vitality_archives and shadow_forgets:
            return "gcp-forgets-vitality-keeps"
        if vitality_archives and shadow_action in {"keep", "protected_hub"}:
            return "gcp-protects-vitality-archives"
        return "agree"

    def _emit_shadow_forget_metrics(
        self,
        *,
        strategy: str,
        comparison: dict[str, Any],
        duration_seconds: float,
    ) -> None:
        """Emit shadow comparison metrics through OTEL."""
        metric_values = comparison.get("metrics", {})
        attrs = {"strategy": strategy, "window_hours": str(comparison.get("window_hours", 168))}
        metrics.shadow_forget_top_k_agreement.record(
            float(metric_values.get("top_k_agreement", 0.0)),
            attrs,
        )
        metrics.shadow_forget_orphan_reclaim.record(
            float(metric_values.get("orphan_reclaim_rate", 0.0)),
            attrs,
        )
        metrics.shadow_forget_load_bearing_protection.record(
            float(metric_values.get("load_bearing_protection_rate", 0.0)),
            attrs,
        )
        metrics.shadow_forget_ldr_edges_at_risk.record(
            float(metric_values.get("ldr_edges_at_risk_sum", 0.0)),
            attrs,
        )
        metrics.shadow_forget_compute_overhead.record(max(0.0, duration_seconds), attrs)

    async def get_lifecycle_stats(
        self,
        organization_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Return lifecycle distribution and vitality histogram for observability."""
        params: list[Any] = []
        org_filter = ""
        if organization_id:
            org_filter = "AND organization_id = $1"
            params.append(str(organization_id))

        async with scoped_acquire_on(
            self.pool, organization_id=organization_id) as conn:
            stage_rows = await conn.fetch(
                f"""
                SELECT lifecycle_stage, COUNT(*) AS count
                FROM memories
                WHERE deleted_at IS NULL {org_filter}
                GROUP BY lifecycle_stage
                """,
                *params,
            )
            histogram_rows = await conn.fetch(
                f"""
                SELECT
                    CASE
                        WHEN vitality_score IS NULL THEN 'unscored'
                        WHEN vitality_score < 0.1 THEN '0.0-0.1'
                        WHEN vitality_score < 0.2 THEN '0.1-0.2'
                        WHEN vitality_score < 0.3 THEN '0.2-0.3'
                        WHEN vitality_score < 0.4 THEN '0.3-0.4'
                        WHEN vitality_score < 0.5 THEN '0.4-0.5'
                        WHEN vitality_score < 0.6 THEN '0.5-0.6'
                        WHEN vitality_score < 0.7 THEN '0.6-0.7'
                        WHEN vitality_score < 0.8 THEN '0.7-0.8'
                        WHEN vitality_score < 0.9 THEN '0.8-0.9'
                        ELSE '0.9-1.0'
                    END AS bucket,
                    COUNT(*) AS count
                FROM memories
                WHERE deleted_at IS NULL {org_filter}
                GROUP BY bucket
                """,
                *params,
            )
            total_count_row = await conn.fetchrow(
                f"""
                SELECT COUNT(*) AS total
                FROM memories
                WHERE deleted_at IS NULL {org_filter}
                """,
                *params,
            )

        default_stages = {
            "active": 0,
            "consolidating": 0,
            "archived": 0,
            "forgotten": 0,
        }
        stage_distribution = {
            row["lifecycle_stage"] or "active": row["count"] for row in stage_rows
        }
        stage_distribution = {**default_stages, **stage_distribution}

        default_histogram = {
            "unscored": 0,
            "0.0-0.1": 0,
            "0.1-0.2": 0,
            "0.2-0.3": 0,
            "0.3-0.4": 0,
            "0.4-0.5": 0,
            "0.5-0.6": 0,
            "0.6-0.7": 0,
            "0.7-0.8": 0,
            "0.8-0.9": 0,
            "0.9-1.0": 0,
        }
        vitality_histogram = {row["bucket"]: row["count"] for row in histogram_rows}
        vitality_histogram = {**default_histogram, **vitality_histogram}

        return {
            "stage_distribution": stage_distribution,
            "vitality_histogram": vitality_histogram,
            "total_memories": total_count_row["total"] if total_count_row else 0,
        }

    async def insert_shadow_score(
        self,
        *,
        memory_id: UUID,
        strategy: str,
        signals: dict[str, Any],
        score: float | None = None,
        shadow_action: str | None = None,
        computed_at: datetime | None = None,
        divergence_tag: str | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Insert a single shadow score sidecar row (feature-flag gated)."""
        if not shadow_forget_enabled():
            return None

        effective_computed_at = self._utc(computed_at) if computed_at else datetime.now(UTC)
        # memory_shadow_scores is org-keyed; bind the org so the sidecar insert
        # shares the scorer's tenant slice.
        async with scoped_acquire_on(
            self.pool, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                f"""
                INSERT INTO memory_shadow_scores (
                    memory_id, strategy, score, shadow_action, signals, computed_at, divergence_tag
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                RETURNING {self._SHADOW_SCORE_COLUMNS}
                """,
                str(memory_id),
                strategy,
                score,
                shadow_action,
                signals,
                effective_computed_at,
                divergence_tag,
            )

        if row is None:
            return None
        return self._shadow_row_to_dict(row)

    async def upsert_shadow_score(
        self,
        *,
        memory_id: UUID,
        strategy: str,
        signals: dict[str, Any],
        score: float | None = None,
        shadow_action: str | None = None,
        computed_at: datetime | None = None,
        divergence_tag: str | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Upsert a shadow score sidecar row keyed by (memory_id, strategy, computed_at)."""
        if not shadow_forget_enabled():
            return None

        effective_computed_at = self._utc(computed_at) if computed_at else datetime.now(UTC)
        async with scoped_acquire_on(
            self.pool, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                f"""
                INSERT INTO memory_shadow_scores (
                    memory_id, strategy, score, shadow_action, signals, computed_at, divergence_tag
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (memory_id, strategy, computed_at)
                DO UPDATE SET
                    score = EXCLUDED.score,
                    shadow_action = EXCLUDED.shadow_action,
                    signals = EXCLUDED.signals,
                    divergence_tag = EXCLUDED.divergence_tag
                RETURNING {self._SHADOW_SCORE_COLUMNS}
                """,
                str(memory_id),
                strategy,
                score,
                shadow_action,
                signals,
                effective_computed_at,
                divergence_tag,
            )

        if row is None:
            return None
        return self._shadow_row_to_dict(row)

    async def get_latest_shadow_score(
        self,
        *,
        memory_id: UUID,
        strategy: str,
        org_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch latest sidecar row for a memory+strategy (feature-flag gated)."""
        if not shadow_forget_enabled():
            return None

        async with scoped_acquire_on(
            self.pool, organization_id=org_id) as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {self._SHADOW_SCORE_COLUMNS}
                FROM memory_shadow_scores
                WHERE memory_id = $1
                  AND strategy = $2
                ORDER BY computed_at DESC
                LIMIT 1
                """,
                str(memory_id),
                strategy,
            )
        if row is None:
            return None
        return self._shadow_row_to_dict(row)

    async def _validate_related_ids(
        self,
        related_ids: list[UUID],
        exclude_id: UUID | None = None,
        conn: asyncpg.Connection | None = None,
        organization_id: UUID | str | None = None,
        user_id: UUID | str | None = None,
    ) -> None:
        """Validate that related memory IDs exist and are not deleted.

        Args:
            related_ids: List of UUIDs to validate.
            exclude_id: Optional ID to exclude from check (for self-reference prevention).
            conn: Optional existing connection to reuse (avoids extra pool acquisition).

        Raises:
            ValueError: If any IDs are invalid, deleted, or self-referencing.
        """
        if not related_ids:
            return

        # Check for self-reference
        if exclude_id and exclude_id in related_ids:
            raise ValueError("A memory cannot reference itself")

        placeholders = ", ".join(f"${i + 1}" for i in range(len(related_ids)))
        query = f"""
            SELECT id, deleted_at FROM memories
            WHERE id IN ({placeholders})
        """

        str_ids = [str(uid) for uid in related_ids]

        if conn is not None:
            rows = await conn.fetch(query, *str_ids)
        else:
            async with scoped_acquire_on(
                self.pool,
                organization_id=organization_id, user_id=user_id
            ) as pool_conn:
                rows = await pool_conn.fetch(query, *str_ids)

        rows_by_id = {str(row["id"]): row for row in rows}
        unique_ids = list(dict.fromkeys(str_ids))
        missing_ids = [uid for uid in unique_ids if uid not in rows_by_id]
        deleted_ids = [
            uid
            for uid in unique_ids
            if uid in rows_by_id and rows_by_id[uid]["deleted_at"] is not None
        ]

        if missing_ids or deleted_ids:
            # Name every offending entry individually. Reporting only the set
            # left callers unable to tell which member of an otherwise-valid
            # list to remove, so the whole update was retried unchanged.
            details = [f"{uid} (soft-deleted)" for uid in deleted_ids] + [
                f"{uid} (not found)" for uid in missing_ids
            ]
            raise ValueError(
                "related_memory_ids contains invalid entries: "
                + ", ".join(details)
                + ". Remove or replace these ids and retry; the rest of the "
                "update is otherwise valid."
            )

    def _row_to_search_dict(self, row: asyncpg.Record) -> dict[str, Any]:
        """Convert a search result row to a dictionary with truncation."""
        content = row["content"]
        truncated = len(content) > self.TRUNCATE_LENGTH
        if truncated:
            content = content[: self.TRUNCATE_LENGTH] + "..."

        related_ids = []
        if row["related_memory_ids"]:
            for uid in row["related_memory_ids"]:
                related_ids.append(uid if isinstance(uid, UUID) else UUID(uid))

        user_id = None
        if row["user_id"]:
            user_id = row["user_id"] if isinstance(row["user_id"], UUID) else UUID(row["user_id"])

        org_id = None
        if row["organization_id"]:
            org_id = (
                row["organization_id"]
                if isinstance(row["organization_id"], UUID)
                else UUID(row["organization_id"])
            )

        return {
            "id": row["id"],
            "username": row["username"],
            "type": row["type"],
            "content": content,
            "content_truncated": truncated,
            "tags": row["tags"],
            "importance": row["importance"],
            "related_memory_ids": related_ids,
            "metadata": row["metadata"] if "metadata" in row.keys() else {},
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            # COMPOSITE relevance score — NOT a pg_trgm similarity, despite the
            # legacy field name. With vector search on this is 0.70 lexical +
            # 0.30 semantic (falling back to the lexical score for rows with
            # no current-model embedding); with it off it is the lexical score.
            # The name is a public contract and must not change.
            "similarity_score": row["sim_score"],
            "user_id": user_id,
            "organization_id": org_id,
            "last_accessed_at": row["last_accessed_at"],
            "lifecycle_stage": (
                row["lifecycle_stage"] if "lifecycle_stage" in row.keys() else "active"
            ),
            "vitality_score": row["vitality_score"] if "vitality_score" in row.keys() else None,
        }

    def _row_to_dict(self, row: asyncpg.Record) -> dict[str, Any]:
        """Convert a database row to a dictionary."""
        # Handle related_memory_ids which may be strings or UUIDs
        related_ids = []
        if row["related_memory_ids"]:
            for uid in row["related_memory_ids"]:
                if isinstance(uid, UUID):
                    related_ids.append(uid)
                else:
                    related_ids.append(UUID(uid))

        # Handle user_id which may not be present in all queries
        user_id = None
        if "user_id" in row.keys() and row["user_id"]:
            user_id = row["user_id"] if isinstance(row["user_id"], UUID) else UUID(row["user_id"])

        # Handle organization_id which may not be present in all queries
        org_id = None
        if "organization_id" in row.keys() and row["organization_id"]:
            org_id = (
                row["organization_id"]
                if isinstance(row["organization_id"], UUID)
                else UUID(row["organization_id"])
            )

        # Handle last_accessed_at
        last_accessed_at = row["last_accessed_at"] if "last_accessed_at" in row.keys() else None

        return {
            "id": row["id"],
            "username": row["username"],
            "type": row["type"],
            "content": row["content"],
            "tags": row["tags"],
            "importance": row["importance"],
            "related_memory_ids": related_ids,
            "metadata": row["metadata"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "deleted_at": row["deleted_at"],
            "user_id": user_id,
            "organization_id": org_id,
            "last_accessed_at": last_accessed_at,
            "version": row["version"] if "version" in row.keys() else 1,
            "lifecycle_stage": (
                row["lifecycle_stage"] if "lifecycle_stage" in row.keys() else "active"
            ),
            "vitality_score": row["vitality_score"] if "vitality_score" in row.keys() else None,
            "vitality_computed_at": (
                row["vitality_computed_at"] if "vitality_computed_at" in row.keys() else None
            ),
        }

    def _shadow_row_to_dict(self, row: asyncpg.Record) -> dict[str, Any]:
        memory_id = (
            row["memory_id"]
            if isinstance(row["memory_id"], UUID)
            else UUID(row["memory_id"])
        )
        model = MemoryShadowScoreModel(
            memory_id=memory_id,
            strategy=row["strategy"],
            score=row["score"],
            shadow_action=row["shadow_action"],
            signals=row["signals"] or {},
            computed_at=row["computed_at"],
            divergence_tag=row["divergence_tag"],
        )
        return asdict(model)

    async def _get_access_counts_last_n_days(
        self,
        memory_ids: list[UUID],
        *,
        days: int,
        now: datetime,
        organization_id: str | None = None,
    ) -> dict[UUID, int]:
        if not memory_ids:
            return {}

        cutoff = now - timedelta(days=days)
        placeholders = ", ".join(f"${i + 1}" for i in range(len(memory_ids)))
        cutoff_param = len(memory_ids) + 1
        query = f"""
            SELECT memory_id, COUNT(*) AS access_count
            FROM memory_access_log
            WHERE memory_id IN ({placeholders})
              AND accessed_at >= ${cutoff_param}
            GROUP BY memory_id
        """
        # Bind the vitality-scorer's org so the access-count slice matches
        # the candidate query.
        async with scoped_acquire_on(
            self.pool, organization_id=organization_id) as conn:
            rows = await conn.fetch(query, *[str(mid) for mid in memory_ids], cutoff)

        counts: dict[UUID, int] = {memory_id: 0 for memory_id in memory_ids}
        for row in rows:
            memory_id = (
                row["memory_id"] if isinstance(row["memory_id"], UUID) else UUID(row["memory_id"])
            )
            counts[memory_id] = row["access_count"]
        return counts

    @staticmethod
    def _compute_p75_baseline(*, counts: list[int], default: int) -> int:
        non_negative = sorted(max(0, c) for c in counts)
        if not non_negative:
            return max(1, default)

        rank = max(1, ceil(0.75 * len(non_negative)))
        p75 = non_negative[rank - 1]
        return max(1, p75 if p75 > 0 else default)

    @staticmethod
    def _map_action_to_lifecycle_stage(action: str) -> str:
        if action == "archive-candidate":
            return "archived"
        if action == "suggest-cleanup":
            return "consolidating"
        return "active"

    @classmethod
    def _resolve_goal_lifecycle_stage(
        cls,
        memory_type: str,
        metadata: dict[str, Any] | None,
    ) -> str | None:
        """Return the lifecycle_stage implied by a goal's metadata.status.

        Returns None when no sync is needed (non-goal type, no metadata,
        no status key, or status not in the mapping).
        """
        if memory_type != "goal" or not metadata:
            return None
        status = metadata.get("status")
        if not isinstance(status, str):
            return None
        return cls._GOAL_STATUS_TO_LIFECYCLE.get(status.lower().strip())

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        if value is None:
            return datetime.now(UTC)
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
