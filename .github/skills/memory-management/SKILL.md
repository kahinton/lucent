---
name: memory-management
description: 'Maintain memory quality — update, consolidate, deduplicate, and organize. Use when memories need cleanup or tag consistency review.'
---

# Memory Maintenance

## Disambiguation

This skill is for **maintaining memory quality** — deduplication, consolidation, tag cleanup, and reorganization of existing memories. Use it when the memory store needs housekeeping.

- To decide **what to save** and how to structure new memories → use **memory-capture**
- To **find** existing memories efficiently → use **memory-search**

## Boundary

**Use memory-management** when maintaining existing memories — deduplication, consolidation, tag normalization, importance recalibration, and staleness cleanup. **Use memory-capture** when deciding what new knowledge to persist and how to structure it. Maintenance vs. creation.

## Core Rule

**Update before create.** Always search before making a new memory:
```
search_memories(query="<topic>", limit=10)
```
If a relevant memory exists, `update_memory` instead of creating a duplicate.

## Scoped Operations

Memory maintenance may run under a **scoped API key** that restricts access:

- **User scope**: Only this user's memories are visible. Consolidation should only merge and organize within this user's memories.
- **Org-shared-only scope**: Only shared memories are visible. Consolidation should only merge shared technical knowledge.

The system enforces scoping at the database layer — you cannot accidentally access out-of-scope memories. Just work with what your searches return.

**Protected tags**: Skip any memory tagged `pinned` or `do_not_consolidate` during maintenance. These are exempt from consolidation, deduplication, and deletion. The `pinned` exemption is also enforced automatically inside the vitality scorer (`_hard_exemption_reason`) — pinned memories short-circuit to the EXEMPT action with reason `hard-exempt-pinned` and never appear in archive/cleanup candidate sets, parallel to the existing `individual` and active-goal exemptions. Toggle the tag via the `pin_memory(memory_id)` / `unpin_memory(memory_id)` MCP tools (idempotent, owner-only ACL, version-bumping).

## Maintenance Procedure

Execute these steps in order when performing a maintenance pass:

1. **Survey the knowledge base** — Start broad. Call `search_memories(query="<topic>", limit=50)` across the major domains you know about (architecture, bugs, preferences, projects, etc.). The goal is to see the full landscape, not just recent entries.
2. **Connect new to old** — For each recent memory (last 24-48 hours), search for
   older memories on the same topic. If a fresh insight is about the *same specific
   subject*, merge it so the knowledge is in one place.
3. **Identify stale memories** — Look for memories with outdated information (old versions, resolved goals, deprecated approaches). Check `created_at` dates and whether content still applies.
4. **Check tag consistency** — Call `get_existing_tags(limit=100)` and look for synonyms (`bug-fix` vs `bugs`), inconsistent formats, or missing standard tags. Normalize to the conventions in [Tag Conventions](#tag-conventions).
5. **Split overgrown memories** — Memories are surfaced by semantic similarity, so
   a memory covering several unrelated subjects is retrieved for all of them and
   useful for none. If a memory has accreted distinct systems, files, or failure
   modes, break it into one focused memory per subject and delete the original.
   This is the higher-value maintenance action; see
   [Consolidation Procedure](#consolidation-procedure).
6. **Recalibrate importance scores** — Review importance ratings against the [Importance Calibration](#importance-calibration) table. Memories that keep proving useful deserve higher importance. Memories that never get retrieved can be lowered.
7. **Report what was changed** — Summarize in your **text output**: how many
   memories split, merged, normalized, or re-scored, and anything needing human
   review. Do not write this summary into a memory.

## When to Update vs. Create

| Situation | Action |
|-----------|--------|
| New info about an existing topic | `update_memory` — append or revise |
| Correction to previously stored content | `update_memory` — fix it |
| Progress on a tracked goal | `update_memory` — update the status |
| Refined understanding of a user | `update_memory` — update their individual memory |
| Completely new topic with no existing memory | `create_memory` |
| Different angle on existing topic (genuinely distinct) | `create_memory` — both have value |

## Size Limits and Large Material

Every memory is capped at 40,000 characters; technical memories at 12,000. A
memory pressing against its cap is usually several subjects in one entry — split
it into focused memories first. If a single coherent subject genuinely needs
more room, it is too big for a memory: store the full artifact with
`store_user_file` (or as a repo doc for code work), then keep a concise memory
that names the file id/path, resolved later with `read_user_file(file_id)` or
`list_user_files`. Never trim detail until the memory is useless, and never pad
one large memory to avoid splitting.

## Consolidation Procedure

Consolidation isn't just about removing duplicates. It's about building a long-term knowledge base where each memory represents the best current understanding of a topic, enriched over time by new observations.

### 1. Find Related Memories Across Time
```
search_memories(query="<topic>", limit=50)
```
Search broadly. A memory from a month ago and one from yesterday might be two pieces of the same puzzle.

### 2. Read Full Content
```
get_memories(memory_ids=["id1", "id2", "id3", ...])
```

### 3. Assess the Relationship

| Relationship | Action |
|-------------|--------|
| Same specific subject, same conclusion | **Merge** — into one focused entry |
| Same specific subject, evolved understanding | **Merge** — the newer insight updates the older knowledge |
| Different systems, files, or failure modes | **Keep separate** — narrow memories retrieve better than broad ones |
| One memory covers several unrelated subjects | **Split** — one memory per subject, then remove the original |
| Old memory superseded by new evidence | **Update old** with new understanding, delete the fragment |
| A memory has grown into a running log or timeline | **Extract the durable facts, discard the narrative** |

**Do not merge on topic alone.** "Both are about memory" or "both are about the
daemon" is not a reason to merge. Merge only when a future retrieval of either
should return the other.

### 4. Choose the Keeper
Pick the memory that is the best foundation for the *narrower* subject — usually
the most precise one, not the most comprehensive. A broad memory that already
covers other topics is a poor keeper: merging into it makes it broader still.

### 5. Merge with Intent
```
update_memory(
  memory_id="<keeper_id>",
  content="<synthesized content — not just concatenated, but integrated>",
  importance=<reassessed importance>,
  expected_version=<current_version>
)
```
The merged content should read as if it was always a single well-written memory. Don't just concatenate — synthesize.

When splitting instead, create one memory per subject, each with the context it
needs to stand alone, then delete the original.

### 6. Delete Fragments
```
delete_memory(memory_id="<absorbed_id>")
```

### 7. Verify
```
get_memories(memory_ids=["<keeper_id>"])
```

**The goal is fewer, richer memories** — not a growing pile of notes. Each memory should represent the current best understanding of its topic, built up from many observations over time.

## Tag Conventions

Before creating any tag, call `get_existing_tags(limit=100)` and reuse what exists.

**Format:** lowercase, hyphenated (`code-review`, `api-design`)

**Common tag categories:**
- Project/repo name
- Domain: `bugs`, `architecture`, `security`, `database`, `performance`
- Source: `daemon`, `daemon-result`, `needs-review`
- Workflow: `self-improvement`, `feedback-processed`, `validated`, `rejection-lesson`

## Importance Calibration

| Score | Use for |
|-------|---------|
| 9-10 | Architecture decisions, security findings, core constraints |
| 7-8 | Bug root causes, user preferences, significant technical work |
| 5-6 | Standard solutions, project context, moderate insights (default) |
| 3-4 | Minor notes, temporary context |

When updating, reassess importance. Did this turn out more or less critical than expected?

## Anti-Patterns

- Bulk-deleting without reading each memory first
- Consolidating memories that are related but cover genuinely different aspects
- Creating a new tag when a synonym already exists (`bug-fix` when `bugs` exists)
- Changing the meaning of a memory during consolidation — preserve intent