---
name: daemon-task-authoring
description: 'Turn a user's durable-work intent into a complete request, then either hand decomposition to the daemon or author the task breakdown yourself. Use for queued work, goal-linked work, task authoring, or task validation failures.'
---

# Durable Work and Daemon Task Authoring

This skill covers two jobs: creating a complete request, and authoring the tasks
inside it. Choosing **who decomposes** is the decision that matters, and it is
recorded on the request so the answer cannot drift later.

| Runtime context | Responsibility | Allowed work creation |
|---|---|---|
| Direct conversation | Recognize intent, create the request, and either hand off or author the plan | `create_request` (with or without `task_plan`), `create_task` |
| Daemon cognitive planner | Turn a request into executable, validated tasks | `create_task` on the request it received |

For the full authoring procedure — plan shape, entry fields, sequencing rules,
and description standards — follow the **request-decomposition** skill. This
skill covers intent classification and validation failures.

## Conversation Path: Activate Durable Work

Use this path whenever a person is talking to Lucent directly. The user does not need to know whether requests, goals, or tasks exist.

### 1. Classify the Intent

- **Direct help now:** answer, investigate, edit, or otherwise work in the conversation. Do not queue a duplicate of work that can be completed now.
- **Durable work:** create a request when the user wants follow-through, background progress, later investigation, a fix, or an outcome that should survive the chat. Phrases such as "look into," "fix," "follow up," "keep working on," or "make sure" are sufficient when their target is clear.
- **Sustained outcome:** also track a goal when the user describes ongoing progress, multiple milestones, a deadline, or an objective that will outlive one request.
- **Recurring automation:** design a workflow or schedule and obtain confirmation before activating it, unless the user explicitly asks for immediate creation.

Tentative brainstorming and questions about what is possible are not authorization to create a request. Ask one focused question only when the necessary outcome or scope is genuinely ambiguous.

### 2. Reuse Existing Work and Goals

1. Call `list_active_work()` before creating a request.
2. Search relevant memories, including goal memories, before creating a goal or request.
3. If an active request already covers the intent, report it and link or update context rather than duplicating work.
4. If a matching goal exists, update or link it. If not, create a goal memory only when the user described an enduring outcome.

### 3. Create a Complete Request

Write a clear title (under 80 characters) and a self-contained description. Include the desired outcome, available context, constraints, and the evidence that will establish completion. For code work, set `target_repo` and narrow with `target_paths` when known.

When a request advances an active structured goal milestone, pass that goal and milestone to `create_request`. Otherwise link the request to the relevant goal after creation.

A request may also carry `backend_id` (coding-engine backend) and `requested_model` (model). For normal tasks these request-level pins are authoritative: every task uses them even if the planner supplied a different default, so set them at request level when the whole request must run one way. Decision-step tasks ignore both. Choose the pair from `list_available_models`' `execution_targets`: pass a row's `model` and `backend_id`. Naming a model alone uses its `default_engine`; the model is not restricted to one engine. For a local-provider backend (Ollama / LM Studio), also choose one of that backend's models — set `requested_model`, or rely on the backend's `config.model`; the request is rejected without one.

```
create_request(
  title="Short title for the work",
  description="Full instructions — everything the daemon needs to do.",
  source="user",
  target_repo="owner/repo",
  target_paths=["relevant/path"]
)
```

### 4. Decide Who Decomposes

Two paths, and exactly one owns the request:

- **Hand off to the daemon** when you cannot honestly write the steps yet — the
  work is exploratory, or the person is describing an outcome without a view on
  how to get there. Create the request with no `task_plan`. The daemon plans it.
- **Author the plan** when the asks are already known: the person named the
  deliverables, you worked out the shape together, or a specific sequence was
  requested. Pass `task_plan` to `create_request`.

Authoring is the normal path whenever the requirement is already clear, and it is
what prevents a request's stated asks from being replaced by a generic breakdown.
See **request-decomposition** for plan shape and the hard rule: more than one task
means `create_request(task_plan=[...])`; a single task added later means
`create_task`.

After either path, tell the user what is being tracked or queued and its expected
next state.

## Daemon Path: Decompose an Accepted Request

Use this path only as the daemon cognitive planner after a request exists and is
still `decomposition_mode='planner'`. Do not ask the chat agent to perform it.

1. **Read the request and context** — Confirm the request is self-contained, inspect linked goals and memories, and identify its completion evidence.
2. **Break into tasks** — Decompose only when multiple independently accountable steps are needed. Keep each task completable within a single 3600-second session (see [Task Size](#task-size)).
3. **Verify task descriptions** — Each task description must be self-contained. An agent reading only the description should understand what to do without external context. Run every description through the [Description Checklist](#description-checklist).
4. **Submit tasks** — Call `create_task()` for each task, setting `request_id` to the request already received. Follow the [Per-Task Authoring](#per-task-authoring) steps below.

## Per-Task Authoring

For each task within a request, follow these steps:

1. **Define the goal** — State the single, specific outcome this task must produce. One task = one deliverable.
2. **Write the description** — Follow the [Description Checklist](#description-checklist). The description must be self-contained — an agent reading only this should know exactly what to do.
3. **Choose agent_type** — Pick a name returned by `list_agent_definitions(status='active')` (the [Agent Type Selection](#agent-type-selection) table gives examples). If it edits files → `code`. If it reads and synthesizes → `research`.
4. **Size the task** — Ensure the task fits within a single 3600-second session (see [Task Size](#task-size)); decompose if too large.
5. **Add context** — Include specific file paths, search terms, constraints, and references to prior task results stored in memory. Omit nothing the agent would need.
6. **Submit** — Call `create_task(request_id=..., title=..., description=..., agent_type=..., model=..., sequence_order=..., backend_id=..., remote_target_id=...)`. `model` is optional: omit it and the daemon selects a default. Set it only when the task clearly needs a specialized capability (see the model-selection skill). Normal tasks use the parent request's `backend_id` and `requested_model`; request-level pins are authoritative and cannot be replaced by a task-level default (decision steps ignore them). To run work on a coding engine, choose an `execution_targets` row from `list_available_models` and set both its `model` and `backend_id`; naming the model alone uses its `default_engine` instead. Do not assume a model is pinned to one engine — the model's `engine` is its default, and any compatible engine is selectable through that engine's backend.

### Where the Task Runs

By default a task runs locally (or in a sandbox when `sandbox_template_id` is
set). To run it on a **remote** — another registered machine that polls this
instance — call `list_remotes()` and pass the chosen id as `remote_target_id`.

```python
create_task(request_id=..., title=..., description=..., remote_target_id="<id>")
```

- Only `status='active'` remotes are targetable; never invent an id.
- A remote-pinned task is invisible to local dispatch and waits for that remote
  to poll. No offline fallback to local execution.
- `remote_target_id` is mutually exclusive with `sandbox_template_id` /
  `sandbox_overrides`, and applies to `agent` tasks only.

Reach for a remote when the work must observe or change a specific machine —
that host's files, its toolchain, its network position — rather than generic
code work that any environment could perform.

#### What the Local Executor Cannot Do

The default local placement is the Lucent agent container: `pwd` is `/app`,
`/Users` does not exist, there is no git binary and no `.git` at any depth,
and only `/app/src` and `/app/daemon` are mounted read-write plus a read-only
`/shared`. pytest and source greps work; diffs, branches, and baseline commit
comparison do not. Any task whose gate or deliverable depends on git — `git diff`,
`git rev-parse`, branch or HEAD inspection, commit comparison — must set
`remote_target_id` with `execution_config={"executor": "engine"}`, `backend_id`,
and `model`; a local dispatch cannot satisfy it, and an edit written to `/app`
carries no diff and cannot be shipped. A host-tree check that lands locally can
still run real git via `DOCKER_HOST=tcp://docker-socket-proxy:2375` and a
read-only bind-mount of the host tree — a fallback reported as a workaround,
never as a passed placement gate; check git in the first shell call.

### Target Repository

Every request that involves code work MUST set `target_repo` in owner/repo format. This enables automatic injection of technical memories into the working agent's context. Optionally set `target_paths` to narrow which areas' conventions are loaded.

Without `target_repo`, the working agent starts with no codebase context and must discover conventions through manual memory searches — which is slow and unreliable.

## Writing Descriptions That Work

The description is the sub-agent's **entire understanding of what to do** (combined with its agent definition). Write it as instructions for a competent engineer who has never seen the codebase.

**Good:**
> Review the test files in `tests/` and identify which core modules in the database layer lack test coverage. List specific functions that have no corresponding tests. Focus on memory operations, search, and API key management.

**Bad:**
> Improve test coverage.

### Description Checklist

- [ ] States the objective clearly (what to produce, not just what area)
- [ ] Names specific files or directories when relevant
- [ ] Defines "done" (what does the output look like?)
- [ ] Says where proof of work goes — in the task's final message, never a text file in the tree (see [Where Proof of Work Goes](#where-proof-of-work-goes))
- [ ] Includes constraints (don't modify X, only look at Y)
- [ ] Self-contained — no references to "the thing we discussed"

### Where Proof of Work Goes

Proof of work belongs in the task's **final message**, never in a text file in the
working tree.

- The parser seam fix of 2026-11-23 means a task's final message is no longer discarded — it is the durable record. State the evidence and the conclusion there, plainly.
- If the output is long, put a compact summary block at the **very top**, so a crash mid-report cannot erase the conclusion.
- A deliverable meant for a human to read in Lucent goes through `store_user_file`, which is not the repo.
- A durable operational fact goes to memory.
- Never ask an agent to create a text file for evidence: no `.lucent-evidence/`, no `*-report.txt` beside the code, no `/tmp` report file referenced from inside a repo task.
- This is distinct from legitimate work products: migrations, source, tests, and config the code requires are **not** evidence files and are unaffected.

## Task Kinds

Task execution is described by two separate things:

- `agent_type` / `agent_definition_id` — **who** does the work (persona, skills,
  tools). Only used by agent-family kinds.
- `task_kind` + `execution_config` — **how** it executes (agent session,
  decision call, fusion, and future command/webhook kinds).

Call `list_task_kinds()` before creating a non-standard task. It returns each
kind's config schema, examples, model/agent/backend requirements, and capability
flags. Pass `task_kind` and `execution_config` to `create_task`; `decision_config`
and `fusion_config` remain accepted aliases for the `decision` and `fusion` kinds.
`agent` is the default kind. Do not send fields from one kind in another kind's
payload.

### Choosing How Work Runs (cost ladder)

Lucent runs work at four increasingly expensive tiers. Always take the cheapest tier that can actually do the job.

| Tier | task_kind | What runs | Cost shape | Use when |
|---|---|---|---|---|
| 1. Code | `script` | A program inside an approved sandbox template. No model, no session, no tokens. Requires `sandbox_template_id`. | ~0 tokens | The steps are known and deterministic: fetch, parse, transform, compare, format, count, gate, notify. Same commands every time. |
| 2. Small decision | `decision` (`agent_type: decision-step` + `decision_config`) | A single System One call to a decision model. No chat session, tools, sandbox, or backend. Questions are noul / choice / score. | One small local call | A bounded judgment over provided text: does this meet the bar, which bucket does this belong in, score against a rubric. |
| 3. Agent | `agent` (default) | A full session: chat model plus tools, potentially many turns. | Most expensive per task | The path is not known in advance; the agent must read, reason, choose what to do next, and act with tools. |
| 4. Fusion | `fusion` | Several candidate chat models plus a decision-model arbiter, optional synthesis and refine. | Highest | Deliberate quality escalation where one model's answer is not trustworthy enough. Never a default. |

The ladder is the point of the platform: cheap automation for repeated work, a small model for cheap analysis, and a full model only where real intelligence is required.

**Hard rules — the ladder is dishonest without them:**

- `script` requires a non-empty, approved `sandbox_template_id` from `list_sandbox_templates()`. Inline `sandbox_config` is rejected, and `remote_target_id` cannot be combined with a script's sandbox. It cannot carry an agent_type, a chat model, a backend, or an engine.
- `script` runs inside a sandbox with NO access to Lucent's database. It can reach only what its template's network policy allows, plus whatever the trigger payload provides on stdin (also written to `LUCENT_TRIGGER_PAYLOAD_FILE`). Never plan a script that needs to read DB state.
- `decision` requires an available decision model (`list_available_models(category='decision')`); omitting `model` lets the daemon select one at dispatch. It cannot carry `output_contract` — the questions are the schema. Question names must be unique; 1–64 questions per step.
- `fusion` multiplies chat-model cost. It is an escalation, not a default, and it is not a substitute for a task whose steps are already known.
- If the cheapest viable tier is unavailable because a prerequisite is missing (no approved sandbox template, no decision model enabled), SAY SO in the plan. Never silently upgrade to a full agent session and present it as the only option.
- Choosing `agent` is a positive decision that the path is genuinely unknown in advance, not a fallback for convenience.

**Only `output_contract` is enforced at dispatch.** The rest of the ladder — which tier you choose, whether its prerequisite exists, and whether an escalation was warranted — is declarative; the runtime cannot tell that an agent session was unnecessary. The written rules are the enforcement, so state the tier and its prerequisite honestly rather than relying on a downstream check.

### Which kind for this task?

1. Are the steps the same every time and expressible as commands? → `script`, provided an approved sandbox template exists.
2. Is it a single bounded judgment over text you can supply? → `decision`.
3. Is the path unknown until someone investigates and acts with tools? → `agent`.
4. Does one model's answer need to be arbitrated against others? → `fusion`, as a deliberate escalation only.

For decision-step config detail — question types, `state`, and `threshold_policy` — see [Decision Steps](#decision-steps) below rather than repeating it here.

## Agent Type Selection

Agent types are dynamic: available definitions depend on the deployment and the
request owner's access. Call `list_agent_definitions(status='active')` and use a
name it returns — it is the source of truth. The table below is examples only,
not an exhaustive list.

| Agent type | Use when | Examples |
|-----------|----------|---------|
| `code` | Task edits files, runs tests, builds, or lints | Fix a bug, write tests, refactor a module |
| `research` | Task investigates, reads, and synthesizes | Compare approaches, audit a dependency, analyze patterns |
| `memory` | Task reads/writes/consolidates memories | Deduplication, tag cleanup, knowledge synthesis |
| `reflection` | Task analyzes behavior and proposes improvements | Review task outcomes, check for recurring failures |
| `documentation` | Task creates or updates documentation | Write a guide, update a README, document an API |
| `planning` | Task decomposes goals into actionable steps | Break down a feature, create a roadmap |
| `assessment` | Task discovers and profiles an environment | New workspace analysis, tool inventory |
| `definition-engineer` | Task creates or improves agent definitions or skills | Build a new agent for a domain, improve an existing skill, extract capability from a pattern |
| `decision-step` | Task is a System One choice/noul/score decision; requires `decision_config` | Classify an input, route a ticket, score a candidate |

**Rule of thumb:** If it edits files → `code`. If it reads and synthesizes → `research`. If it touches memories → `memory`.

### Decision Steps

Use `agent_type="decision-step"` when the deliverable is a typed answer from a
System One decision model, not prose or code. One task = one decision call.

- Call `list_available_models(category="decision")` and choose an id from its
  `decision_models` list. You may omit the model entirely and the daemon will
  select an available decision model at dispatch.
- `decision_config` requires a non-empty `questions` list (1–64). Each question
  has `name`, `type` (`noul`, `choice`, or `score`), `instructions`, and
  `criteria` for choice/score questions.
- `state` is optional named text fields. The executor also provides the parent
  request and completed sibling task results, so a step can score upstream work.
- `threshold_policy` is optional:
  `{questions: {name: {min: 0.0–1.0}}, on_fail: "fail_task" | "needs_review"}`.
- Name the decision model once — via `model=<decision id>` or
  `decision_config.model`, never both. `model="auto"`, `backend_id`,
  `output_contract`, and `fusion_config` do not apply to decision steps.

```json
create_task(
  request_id="<request-id>",
  title="Decide whether the release is ready",
  agent_type="decision-step",
  model="<decision id>",
  decision_config={
    "questions": [
      {"name": "ready", "type": "noul",
       "instructions": "The release evidence shows every blocking check passes."}
    ],
    "state": {"release": "2026.10"},
    "threshold_policy": {
      "questions": {"ready": {"min": 0.8}},
      "on_fail": "needs_review"
    }
  }
)
```

Decision models are never valid for chat or normal code/research tasks. They
also do not appear in `execution_targets`; `decision_models` is their dedicated
selection list.

## Task Size

Tasks must complete within a single 3600-second session. If a task is too large, decompose it:

### Sequential Pattern (each builds on the last)
```
Task 1 (research): "Analyze test coverage gaps in the database layer"
  → Result stored in memory
Task 2 (code): "Write tests for the gaps identified in Task 1. Search memory for the analysis results."
  → References Task 1 via memory
Task 3 (code): "Run the new tests and fix any failures."
```

### Parallel Pattern (independent tasks, same cycle)
```
Task A (code): "Fix the SQL injection vulnerability in the search module"
Task B (documentation): "Update README with the new API endpoints"
Task C (research): "Investigate connection pool sizing best practices"
```

## Validation

After completion, the daemon validates task results:
- Result must be non-empty (>=100 characters)
- Must not contain only error messages
- Must reference the task objective

**Common validation failures and their causes:**
| Failure | Root cause | Fix |
|---------|-----------|-----|
| Generic output | Description too vague | Be more specific about what to produce |
| Timeout | Scope too large | Decompose into smaller tasks |
| Error-only output | Wrong agent_type or missing tools | Match agent to required capabilities |
| Empty result | Agent couldn't find what was described | Verify file paths and search terms exist |

## Anti-Patterns

- **Demanding internal vocabulary:** Waiting for a user to say "create a request" or "make a goal" → classify the outcome and take the appropriate conversation-path action.
- **Split authorship:** Creating a request with no plan and then bolting on tasks yourself → the composer may already own it. Pick one decomposition path in step 4 and stay on it.
- **Task-per-sentence:** Mirroring every clause of the request into its own task → group into accountable deliverables.
- **Goal inflation:** Creating a goal for every task → use a goal only for an enduring outcome with meaningful progress to track.
- **Circular tasks:** "Review the last task's output and create a new task" → infinite loop
- **Approval-dependent chains:** Task B needs Task A approved, but approval is async → B stalls
- **Overly ambitious scope:** "Refactor the entire auth system" → timeout, partial results, validation failure
- **Vague instructions:** "Make it better" → agent has no way to determine success
- **Agent session to run three fixed commands:** A deterministic sequence that always runs the same way belongs in a `script` task on an approved sandbox template, not a full session.
- **Decision step given tools or a chat model:** A `decision` kind is one System One call with no session, sandbox, or backend. If the step must read files or act, it is an agent task.
- **Fusion for a routine task:** Fusion multiplies chat-model cost. Reserve it for genuine quality escalation, never as a default.
- **Script task that expects database access:** Scripts run in a sandbox with no access to Lucent's database. Anything that must read DB state is not a script.
- **Silently upgrading tiers because a prerequisite was missing:** If no approved sandbox template or decision model exists, say so in the plan instead of presenting a full agent session as the only option.