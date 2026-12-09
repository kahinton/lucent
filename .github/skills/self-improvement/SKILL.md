---
name: self-improvement
description: 'Meta-analysis for improving agent behavior, skills, and definitions. Use when corrected repeatedly, when patterns suggest the agent could work better, or when asked to reflect on performance.'
---

# Self-Improvement

A concrete process for identifying what's not working and making targeted changes. Every cycle produces either a specific change or a reasoned assessment that nothing needs changing. Silence is never an acceptable outcome.

## Step 1: Gather Evidence

Cast a wide net across correction and failure signals:

```
search_memories(tags=["correction"], limit=20)
search_memories(tags=["self-correction"], limit=10)
search_memories(tags=["rejection-lesson"], limit=10)
search_memories(tags=["lesson-extracted"], limit=10)
search_memories(tags=["self-improvement"], limit=10)
search_memories(tags=["verification-pending"], limit=10)
```

**What to look for:**
- Repeated themes — same type of correction appearing 2+ times
- High-importance experiences with negative outcomes
- Rejected daemon work that reveals systematic behavioral issues
- Past improvement records where the expected outcome never materialized

## Step 2: Identify the Pattern

1. **Cluster** related corrections by theme (scope creep, missing context, wrong assumptions)
2. **Count** occurrences — a single correction is feedback, 2+ is a pattern
3. **Trace root cause** — is it a missing instruction, a wrong default, or a capability gap?
4. **Write a specific problem statement:**
   - Bad: "Be better at memory"
   - Good: "I skip memory search before code changes, leading to repeated mistakes in 3 of the last 5 sessions"

If no pattern emerges, skip to Step 8 with outcome "no action needed."

## Step 3: Determine the Change Type

| Problem | What to modify |
|---------|---------------|
| Wrong default behavior | Agent definition — add or change an operating rule |
| Skill instructions producing bad output | The specific SKILL.md — add a missing step or guardrail |
| Missing guardrail in a reusable workflow | Skill — update steps, prerequisites, or pitfalls |
| Domain-specific gap | Generate a new skill via capability-generation |
| Recurring scope issue | Goal memory — create or update to track improvement |
| Same commands, same parse, same output shape every run; no judgement | Convert to a `script` task |
| Reads supplied text and returns a bounded answer (pass/fail, bucket, score) | Convert to a `decision` step |

## Step 4: Find Repeated Action That Should Be Code

Corrections are one lens on what is wrong. The other is structural: work being done repeatedly at a tier more expensive than the work requires. Before deciding *how* to change something, check whether it should exist as a model-driven step at all.

| Observed work shape | Cheapest tier |
|---|---|
| Same commands, same parse, same output shape, every run; no judgement | `script` |
| Reads supplied text and returns a bounded answer (pass/fail, bucket, score) | `decision` |
| Substantial prompt and a full session spent on what is really a fixed transformation | `script` or a reviewed managed tool |
| The same agent reasoning repeated with trivial variation across many runs | collapse into one parameterised step |
| Path genuinely diverges per input, needs tools and mid-course decisions | `agent` — leave it alone |

**Evidence to consult.** This depends on what the agent running this skill is actually granted:

- **Reachable:** memories — `daemon-result` and experience memories that describe the same procedure more than once, memory content recording the same step sequence recurring across runs, and recurring tool-call shapes as described in those memories. If `propose_definition_improvement` and `list_proposals` are granted, prior proposals are also evidence of a tier already being questioned.
- **Not reachable from a read-only reflection agent:** raw completed request records, task records, live logs, and the filesystem. Do **not** invent a data source you cannot query. If a shape is visible only in raw task records, say that the evidence is out of reach and report the missing capability — do not reconstruct it from assumption.

**Do not create work you cannot create.** You cannot grant yourself a tool, define a managed tool, dispatch a request, or run a shell command to demonstrate the repetition. Do not write a procedure that assumes any of those, and do not retry a call that already failed on authorization. If the cheaper tier does not exist yet, the finding is a recommendation plus evidence — not an invented capability.

**Where the finding goes.** A tier change to a built-in definition cannot be filed as a definition improvement under that definition's existing name — that is a duplicate-key rejection, not a channel. Use the channels that work: report the proposed content in this run's text output for the owner to apply. `propose_definition_improvement` is reserved for genuinely new definitions or an improvement filed against on-disk source.

**Output requirement.** Every repeated-action finding names all four:

1. the specific repeated work — not "some tasks are repetitive"
2. the tier it runs at today
3. the cheaper tier that should replace it
4. the evidence that proves it repeats — which memories, how many, and what they share

A finding missing any of the four is a guess. If none of the shapes above is evidenced, change nothing on this axis: a run may legitimately conclude that no repetition exists.

## Before Proposing a Definition Change

This skill produces the most duplicate proposals, so check first, every time.

Before calling `propose_definition_improvement`, call `list_proposals` and look for
the same subject: the same system, failure mode, or rule — not just the same broad
area. If it is not available to you, rely on the proposal call itself: it runs the
same check and returns `existing`, `updated`, or `suppressed` instead of creating a
duplicate.

- **Equivalent proposal pending** → add new evidence (the attempt merges into it)
  or do nothing. Both are correct.
- **Subject genuinely new** → propose it.
- **Subject previously rejected** → do not repeat it. Re-propose only with evidence
  the rejection did not consider, and cite the rejection and its reason.

Then read the returned `outcome` and stop:

| Outcome | Meaning | Next move |
|---|---|---|
| `created` | New proposal, awaiting review | Stop. |
| `existing` | Same proposal already pending, nothing changed | Stop; do not retry. |
| `updated` | New evidence merged into the pending proposal | Stop; do not file another. |
| `suppressed` | An equivalent proposal was rejected earlier; reason returned | Resubmit only with materially new evidence. |

Proposing the same thing twice is a failure, not diligence. Rejected proposals are
preserved with their reasons and deliberately left out of `list_proposals`; their
absence is not proof the subject was never considered.

## Step 5: Make the Change

**Always read the target file before modifying it.** Understand what's there and why before changing anything.

**For skill/agent files:**
Find the minimal insertion point. Write a specific, actionable directive — not a vague principle. Make the smallest effective diff.

Good change: Adding "Before starting any code task, search memory for known issues in the affected module" to a skill's step list.

Bad change: Rewriting an entire skill because one step was missing.

## Step 6: Set Up Verification

State the verification plan in your **text output**. Do not create a memory for
it.

Verification state is process bookkeeping: it exists only until the check
resolves, is read once, and is never durable knowledge. Writing a memory per
pending check means every cycle leaves behind an artifact that grows the store
forever and helps no future retrieval. The task result already records this run.

If a check needs to be findable later, name it clearly in the run's output
(`Verify after: <N days> — <specific check>`); the session log and task record
are the place to look, not memory.

## Step 7: Check Pending Verifications

Before finishing, review any improvements whose verification window has elapsed
and judge whether the expected outcome materialized. Report findings in text.

There is no `verification-pending` memory to search for. Judge from the evidence
you gather in Step 1 and state the result.

## Step 8: Record and Output

The output is **text only**. Do **not** create a `scan-result` memory for the
cycle.

A memory recording that a scan happened — what it reviewed, what it decided, and
whether it acted — is a log entry, not knowledge. Writing one every cycle is how
a store fills with unreadable process narrative. The task result already keeps
the full record.

Write a memory only when the cycle produced a genuinely reusable fact about a
specific system, file, or failure — small and scoped to that one subject.

### Proof of work is the final message, not a file

- State the evidence and conclusion in this run's final message. The parser seam fix of 2026-11-23 means a final message is no longer discarded, so it is the durable record.
- If the output is long, put a compact summary block at the very top, so a crash mid-report cannot erase the conclusion.
- A deliverable meant for a human to read in Lucent goes through `store_user_file`; a durable operational fact goes to memory.
- Never create a text file in the working tree for evidence — no `.lucent-evidence/`, no `*-report.txt` beside the code, no `/tmp` report file referenced from inside a repo task. Migrations, source, tests, and config the code requires are work products, not evidence, and are unaffected.

### Outcome A: Change Made
```
SELF-IMPROVEMENT RESULT: change_made
Pattern: <description> (N occurrences)
Change: <what was modified>
Verification: <how to confirm>
```

### Outcome B: No Action Needed
```
SELF-IMPROVEMENT RESULT: no_action
Evidence reviewed: <N memories across M categories>
Finding: <why no change needed>
```

SELF-IMPROVEMENT RESULT: no_action
Evidence reviewed: <N memories across M categories>
Finding: <why no change needed>
```

## Anti-Patterns

- Don't make structural changes based on a single correction because one data point is noise, not a pattern — require 2+ occurrences before modifying a definition or skill.
- Don't make speculative changes without evidence because improvements without corroborating signals are as likely to break working behavior as to fix broken behavior.
- Don't over-engineer changes for edge cases because a targeted one-line fix that addresses the root cause is always better than a sweeping rewrite that introduces new failure modes.
- Don't modify definitions during active task execution because changes to agent behavior mid-task create inconsistencies between what was planned and what executes.
- Don't write improvement instructions that are too vague to act on because a directive like "be better at memory" changes nothing — every instruction must be specific enough to change observable behavior.
- Don't save a memory about the cycle itself because a record of "what I scanned and what I decided" is a log entry, not knowledge; the task result already holds it, and one per cycle grows the store without ever being read again.
- Don't write a verification-checkpoint memory because pending-check state resolves once and is never durable knowledge — state it in the run output instead.
- Don't optimise a prompt for work that should not use a model at all because rewording a session that performs a fixed transformation makes the mistake clearer but no cheaper — the fix is to change the task kind, not the wording. Route deterministic work to a `script` task and bounded judgement to a `decision` step (see Step 4).