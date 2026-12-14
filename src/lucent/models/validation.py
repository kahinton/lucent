"""Validation utilities for memory metadata, tags, and content quality."""

import json
import re
from typing import Any, get_args, get_origin

from pydantic import ValidationError
from pydantic.fields import FieldInfo

from lucent.models.memory import (
    MAX_MEMORY_CONTENT_CHARS,
    ExperienceMetadata,
    GoalMetadata,
    IndividualMetadata,
    MemoryType,
    ProceduralMetadata,
    TechnicalMetadata,
)

# Mapping of memory types to their metadata models
METADATA_MODELS = {
    MemoryType.EXPERIENCE: ExperienceMetadata,
    MemoryType.TECHNICAL: TechnicalMetadata,
    MemoryType.PROCEDURAL: ProceduralMetadata,
    MemoryType.GOAL: GoalMetadata,
    MemoryType.INDIVIDUAL: IndividualMetadata,
}

# Also support string keys for convenience
METADATA_MODELS_BY_STR = {
    "experience": ExperienceMetadata,
    "technical": TechnicalMetadata,
    "procedural": ProceduralMetadata,
    "goal": GoalMetadata,
    "individual": IndividualMetadata,
}


def validate_metadata(
    memory_type: str | MemoryType, metadata: dict[str, Any] | None
) -> dict[str, Any]:
    """Validate and normalize metadata for a given memory type.

    Args:
        memory_type: The type of memory (string or MemoryType enum).
        metadata: The metadata dict to validate. Can be None or empty.

    Returns:
        Validated and normalized metadata dict.

    Raises:
        ValueError: If the memory type is invalid or metadata doesn't match the schema.
    """
    # Handle empty/None metadata - return empty dict
    if not metadata:
        return {}

    # Normalize memory type to string
    if isinstance(memory_type, MemoryType):
        type_str = memory_type.value
    else:
        type_str = memory_type.lower()

    # Get the appropriate metadata model
    metadata_model = METADATA_MODELS_BY_STR.get(type_str)
    if metadata_model is None:
        raise ValueError(f"Invalid memory type: {memory_type}")

    # Validate metadata against the model
    try:
        validated = metadata_model.model_validate(metadata)
        # Convert back to dict, excluding unset/None values for cleaner storage
        # Use mode='json' to properly serialize enums, datetimes, etc.
        return validated.model_dump(exclude_none=True, exclude_unset=False, mode="json")
    except ValidationError as e:
        # Format a nice error message
        errors = []
        for error in e.errors():
            loc = ".".join(str(part) for part in error["loc"])
            msg = error["msg"]
            errors.append(f"  - {loc}: {msg}")

        error_msg = f"Invalid metadata for {type_str} memory:\n" + "\n".join(errors)
        raise ValueError(error_msg) from e


def get_metadata_schema(memory_type: str | MemoryType) -> dict[str, Any]:
    """Get the JSON schema for a memory type's metadata.

    Useful for documentation and client-side validation.

    Args:
        memory_type: The type of memory.

    Returns:
        JSON schema dict for the metadata model.

    Raises:
        ValueError: If the memory type is invalid.
    """
    # Normalize memory type to string
    if isinstance(memory_type, MemoryType):
        type_str = memory_type.value
    else:
        type_str = memory_type.lower()

    metadata_model = METADATA_MODELS_BY_STR.get(type_str)
    if metadata_model is None:
        raise ValueError(f"Invalid memory type: {memory_type}")

    return metadata_model.model_json_schema()


def get_metadata_field_descriptions(memory_type: str | MemoryType) -> dict[str, str]:
    """Get field descriptions for a memory type's metadata.

    Useful for UI hints and documentation.

    Args:
        memory_type: The type of memory.

    Returns:
        Dict mapping field names to their descriptions.

    Raises:
        ValueError: If the memory type is invalid.
    """
    # Normalize memory type to string
    if isinstance(memory_type, MemoryType):
        type_str = memory_type.value
    else:
        type_str = memory_type.lower()

    metadata_model = METADATA_MODELS_BY_STR.get(type_str)
    if metadata_model is None:
        raise ValueError(f"Invalid memory type: {memory_type}")

    descriptions = {}
    for name, field in metadata_model.model_fields.items():
        descriptions[name] = field.description or ""

    return descriptions


def _format_type_for_docs(field_info: FieldInfo, annotation: Any) -> str:
    """Format a field's type annotation for documentation."""
    origin = get_origin(annotation)
    args = get_args(annotation)

    # Handle Optional (Union with None)
    if origin is type(None) or annotation is type(None):
        return "null"

    # Handle Union types (e.g., str | None)
    if origin is type(str | int):  # UnionType
        non_none_args = [a for a in args if a is not type(None)]
        if len(non_none_args) == 1:
            return _format_type_for_docs(field_info, non_none_args[0])
        return " | ".join(_format_type_for_docs(field_info, a) for a in non_none_args)

    # Handle list types
    if origin is list:
        if args:
            inner = _format_type_for_docs(field_info, args[0])
            return f"[{inner}, ...]"
        return "[...]"

    # Handle dict types
    if origin is dict:
        return "{...}"

    # Handle enums
    if hasattr(annotation, "__members__"):
        values = [f'"{v.value}"' for v in annotation]
        return " | ".join(values)

    # Handle Pydantic models (nested objects)
    if hasattr(annotation, "model_fields"):
        return "{" + ", ".join(annotation.model_fields.keys()) + "}"

    # Basic types
    if annotation is str:
        return "string"
    if annotation is int:
        return "integer"
    if annotation is float:
        return "number"
    if annotation is bool:
        return "boolean"

    # datetime
    if hasattr(annotation, "__name__") and annotation.__name__ == "datetime":
        return "ISO datetime string"

    return str(annotation.__name__) if hasattr(annotation, "__name__") else str(annotation)


def _is_field_required(field_info: FieldInfo) -> bool:
    """Check if a field is required (no default value)."""
    return field_info.is_required()


def generate_metadata_docs_for_type(memory_type: str) -> str:
    """Generate LLM-friendly documentation for a single memory type's metadata.

    Args:
        memory_type: The memory type string.

    Returns:
        Formatted documentation string for this type's metadata.
    """
    metadata_model = METADATA_MODELS_BY_STR.get(memory_type)
    if metadata_model is None:
        return f"Unknown type: {memory_type}"

    lines = ["{"]

    for name, field_info in metadata_model.model_fields.items():
        annotation = metadata_model.__annotations__.get(name)
        type_str = _format_type_for_docs(field_info, annotation)
        desc = field_info.description or ""
        required = _is_field_required(field_info)
        req_marker = " (REQUIRED)" if required else ""

        lines.append(f'    "{name}": {type_str}{req_marker} - {desc},')

    lines.append("}")
    return "\n".join(lines)


def generate_all_metadata_docs() -> str:
    """Generate complete metadata documentation for all memory types.

    This is auto-generated from the Pydantic models, so it stays in sync
    with the actual validation rules.

    Returns:
        Complete documentation string for the create_memory tool.
    """
    docs = []

    type_descriptions = {
        "experience": "events, decisions, lessons learned",
        "technical": "code, solutions, patterns, technical knowledge",
        "procedural": "step-by-step processes, workflows",
        "goal": "objectives, milestones, progress tracking",
        "individual": "information about people",
    }

    for type_name, description in type_descriptions.items():
        docs.append(f'FOR type="{type_name}" ({description}):')
        docs.append(generate_metadata_docs_for_type(type_name))
        docs.append("")

    return "\n".join(docs)


# Pre-generate the documentation for use in tool docstrings
METADATA_DOCS = generate_all_metadata_docs()


# ── Tag normalization (workflow-audit/phase-4) ────────────────────────────

# Prohibited tags → canonical replacements. Sourced from
# .github/skills/workflow-conventions.md § "Prohibited Tags".
PROHIBITED_TAG_MAP: dict[str, str] = {
    "awaiting-approval": "needs-review",
    "pending-review": "needs-review",
    "from-daemon": "daemon",
    "daemon-service": "daemon",
    "user-approved": "feedback-approved",
}

TECHNICAL_MEMORY_MAX_CONTENT_CHARS = 12_000
# Every memory type shares MAX_MEMORY_CONTENT_CHARS as its absolute ceiling;
# technical memories keep the stricter tier above. The remedy below is part of
# the error contract so every write path tells the caller how to keep the full
# artifact retrievable instead of merely rejecting the write.
MEMORY_CONTENT_LIMIT_REMEDY = (
    "Persist the full content with store_user_file (or as a repo doc for "
    "code work), then store a concise memory that references that file by "
    "id/path so it can be retrieved later — read_user_file by id, or "
    "list_user_files to find it."
)


class MemoryContentTooLargeError(ValueError):
    """Raised when memory content exceeds the limit for its type."""


def memory_content_char_limit(memory_type: str | MemoryType) -> int:
    """Return the content-character limit that applies to a memory type."""
    type_str = (
        memory_type.value
        if isinstance(memory_type, MemoryType)
        else str(memory_type).lower()
    )
    if type_str == MemoryType.TECHNICAL.value:
        return TECHNICAL_MEMORY_MAX_CONTENT_CHARS
    return MAX_MEMORY_CONTENT_CHARS


def validate_memory_content_length(
    memory_type: str | MemoryType,
    content_length: int,
    *,
    memory_id: object | None = None,
) -> None:
    """Reject content over its type's limit with an actionable error.

    Raises:
        MemoryContentTooLargeError: if ``content_length`` exceeds the limit.
    """
    limit = memory_content_char_limit(memory_type)
    if content_length <= limit:
        return

    type_str = (
        memory_type.value
        if isinstance(memory_type, MemoryType)
        else str(memory_type).lower()
    )
    if type_str == MemoryType.TECHNICAL.value:
        limit_label = "technical memories"
        ceiling = (
            f" (the ceiling for all memory types is "
            f"{MAX_MEMORY_CONTENT_CHARS:,} characters)"
        )
    else:
        limit_label = "any memory"
        ceiling = ""

    subject = f"Memory {memory_id}" if memory_id is not None else "Memory"
    raise MemoryContentTooLargeError(
        f"{subject} content is {content_length:,} characters, exceeding the "
        f"{limit:,}-character limit for {limit_label}{ceiling}. "
        f"{MEMORY_CONTENT_LIMIT_REMEDY}"
    )


def validate_memory_content_size(
    memory_type: str | MemoryType,
    content: str | None,
) -> None:
    """Reject ``content`` when it exceeds its type's character limit."""
    if content is None:
        return
    validate_memory_content_length(memory_type, len(content))

TECHNICAL_MEMORY_ANCHOR_FIELDS = (
    "category",
    "repo",
    "directory",
    "filename",
    "language",
    "code_snippet",
    "version_info",
)
TECHNICAL_MEMORY_TASK_REPORT_STRUCTURAL_MARKERS = (
    "## deliverables",
    "**deliverable**",
    "**deliverables**",
    "pr link:",
    "pr creation link:",
)
TECHNICAL_MEMORY_TASK_REPORT_AMBIGUOUS_MARKERS = (
    "branch:",
    "commit sha:",
    "pr:",
    "task complete",
    "done.",
)


def _normalize_tag_text(tag: str) -> str:
    """Normalize a user/model supplied tag to canonical lowercase kebab-case."""
    normalized = re.sub(r"[\s_]+", "-", str(tag).strip().lower())
    normalized = re.sub(r"-+", "-", normalized).strip("-")
    milestone_match = re.fullmatch(r"(?:m|milestone-)(\d+)", normalized)
    if milestone_match:
        return f"milestone-{int(milestone_match.group(1))}"
    return normalized


def _coerce_metadata_dict(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Return metadata as a dict, tolerating legacy JSON-string rows."""
    if isinstance(metadata, dict):
        return metadata
    if isinstance(metadata, str):
        try:
            parsed = json.loads(metadata)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def normalize_tags(tags: list[str] | None, *, is_daemon: bool = False) -> list[str]:
    """Normalize memory tags: replace prohibited tags and auto-tag daemon content.

    Args:
        tags: Raw tag list (may be None).
        is_daemon: True when the caller is the daemon-service user.

    Returns:
        Deduplicated, normalized tag list.
    """
    if not tags:
        tags = []

    normalized: list[str] = []
    for tag in tags:
        cleaned = _normalize_tag_text(tag)
        if not cleaned:
            continue
        replacement = PROHIBITED_TAG_MAP.get(cleaned)
        normalized.append(replacement if replacement else cleaned)

    # Daemon-created content must carry the 'daemon' tag for discoverability
    if is_daemon and "daemon" not in normalized:
        normalized.append("daemon")

    # Deduplicate while preserving order
    seen: set[str] = set()
    deduped: list[str] = []
    for tag in normalized:
        if tag not in seen:
            seen.add(tag)
            deduped.append(tag)
    return deduped


def validate_memory_content_quality(
    memory_type: str | MemoryType,
    content: str,
    *,
    metadata: dict[str, Any] | None = None,
    tags: list[str] | None = None,
) -> None:
    """Validate memory content quality rules that require context beyond metadata.

    The cleanup/consolidation job is intentionally retired, so memory quality has
    to be protected at write time. Today only technical memories need strict
    shape checks because they are injected as operational context for future
    agents; experience/goal memories can be narrative and longer-lived logs.

    Raises:
        ValueError: If the content is unsuitable for the requested memory type.
    """
    type_str = memory_type.value if isinstance(memory_type, MemoryType) else memory_type.lower()
    if type_str != MemoryType.TECHNICAL.value:
        return

    _validate_technical_memory_quality(content, metadata=metadata, tags=tags)


def _validate_technical_memory_quality(
    content: str,
    *,
    metadata: dict[str, Any] | None,
    tags: list[str] | None,
) -> None:
    stripped = (content or "").strip()
    if not stripped:
        raise ValueError("Technical memory content cannot be empty.")

    normalized_metadata = _coerce_metadata_dict(metadata)
    has_anchor = any(
        bool(str(normalized_metadata.get(field) or "").strip())
        for field in TECHNICAL_MEMORY_ANCHOR_FIELDS
    )
    if not has_anchor:
        raise ValueError(
            "Technical memories must include metadata that anchors the knowledge "
            "to a technical area: at least one of metadata.category, repo, "
            "directory, filename, language, code_snippet, or version_info. "
            "Use type='experience' for task outcomes, research notes, reviews, "
            "or session narratives."
        )

    # The technical tier's stricter limit uses the same actionable error as
    # the absolute ceiling, so the caller always gets the file-reference remedy.
    validate_memory_content_length("technical", len(stripped))

    preview = stripped[:2_000].lower()
    has_structural_marker = any(
        marker in preview for marker in TECHNICAL_MEMORY_TASK_REPORT_STRUCTURAL_MARKERS
    )
    ambiguous_marker_count = sum(
        1 for marker in TECHNICAL_MEMORY_TASK_REPORT_AMBIGUOUS_MARKERS if marker in preview
    )
    if has_structural_marker or ambiguous_marker_count >= 2:
        raise ValueError(
            "This looks like a task report, PR summary, or deliverable index, "
            "not reusable technical knowledge. Store it as an experience memory "
            "or task output; reserve technical memories for durable system "
            "behavior, architecture, code patterns, constraints, and runbook facts."
        )
