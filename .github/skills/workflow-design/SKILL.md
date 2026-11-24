---
name: workflow-design
description: 'Use when helping a user design, draft, validate, or create Lucent workflows with schedule, manual, webhook, or integration-event triggers and ordered task/server actions.'
---

# Workflow Design

This skill turns a plain-language automation idea into a safe Lucent workflow that fits the request/task/review model.

## Before Starting

1. Read the host-provided `Active User Context` system block.
2. Inspect active agents with `list_agent_definitions(status="active")` before naming any `agent_type`.
3. Inspect existing workflows with `list_workflows` when the user may be duplicating or changing an existing automation.
4. Inspect available models with `list_available_models` before recommending model overrides.
5. Ask at most three clarifying questions if the trigger, action output, or review criteria are ambiguous.

## Procedure

### Step 1: Classify the Trigger

Map the user's description to exactly one trigger type:

- `schedule` — time-based repeat or one-time run.
- `manual` — user intentionally starts it from the workflow detail page.
- `webhook` — an external service sends an HTTP event to Lucent.
- `integration_event` — a named provider event such as `github_app.pull_request.opened`.

For scheduled workflows:
- Use `cron` when the user names calendar/time semantics such as weekday, business day, or 9 AM.
- Use `interval` when the user says every N minutes/hours/days.
- Use `once` only for a one-shot run.

### Step 2: Design the Request Template

Create a request template that a human can understand in Activity:

- `title_prefix`: `[Scheduled]` for schedule triggers, `[Workflow]` otherwise.
- `title`: short, specific, and stable. Use `{workflow_title}` or `{event_summary}` only when they improve clarity.
- `description`: explain why the run exists, what inputs it uses, and what success means.
- `dependency_policy`: default to `strict`; use `permissive` only when independent actions can partially succeed.

### Step 3: Design Ordered Actions

Create one to five actions. Each action must include:

- `action_type: "task"` for agent-dispatched work.
- `title`: verb phrase with a concrete deliverable.
- `description`: exact task instructions including what outputs to record.
- `agent_type`: choose an active agent returned by `list_agent_definitions`; never invent labels such as `general-purpose`.
- `priority`: inherit the workflow priority unless one action is clearly urgent.
- `sequence_order`: zero-based ordering.

Use multiple actions only when order or accountability matters. Do not create multiple actions just to look thorough. If you cannot verify an agent type is active, use `code` for implementation/verification work, `documentation` for docs/changelog work, `research` for investigation, `memory` for memory maintenance, `api-testing` for endpoint checks, or `lucent` for coordination — but only when those names appear in the active-agent list.

### Cost ordering across actions

Each action independently picks its own execution tier, cheapest first:

`script` (no model) < `decision` (one small local call) < `agent` (full
session) < `fusion` (multiple chat models).

Always choose the cheapest tier that can actually do the job. Most workflows
should put a cheap gate action first, so a run that has nothing to do never
reaches an agent. A workflow made entirely of agent actions for mechanical
work is a design defect worth fixing before creation.

### Script Action (gate before spending)

Use a `script` action as order 0 to decide cheaply whether the run has
anything to do at all — then let later actions be skipped or short-circuit
instead of paying for them unconditionally. Deterministic work belongs here
and never in an agent prompt: fetch, parse, compare, count, format, and notify
are all script steps. "Fetch the file, count the rows, and stop if the count
is zero" written as an agent prompt is an expensive way to run a script.

A script action is still `action_type: "task"`. It carries:

- `task_kind: "script"` and an `execution_config` whose `source` is either
  `"inline"` (plus the `script` body) or `"git"` (plus `repo_url`, `path`, and
  `ref`).
- `sandbox_template_id` from `list_sandbox_templates()`. Only approved
  templates are accepted; inline sandbox configuration is rejected.

The sandbox has **no access to Lucent's database**. A gate script must work
from the trigger payload and its allowed network hosts, never from DB reads.
This limitation is the reason most naive gates cannot be scripts — if the
decision needs a row Lucent already stores, the gate is not a script.

The trigger payload arrives on stdin as a JSON envelope
(`{kind, content_type, byte_size, payload}`), and the raw payload is also
written to a file whose path is exported as `LUCENT_TRIGGER_PAYLOAD_FILE`,
unless the action authors an explicit `stdin`.

To actually short-circuit the run, put a `gate` in the action's
`output_contract`: the runtime reads `gate.path` from the parsed result and,
when it equals `gate.stop_value`, stops the remaining actions
(`action: "stop_flow"`, the default).

Illustrative order-0 action:

```json
{
  "action_type": "task",
  "task_kind": "script",
  "title": "Gate: is there anything to do?",
  "sequence_order": 0,
  "sandbox_template_id": "<approved template id>",
  "execution_config": {
    "source": "inline",
    "script": "#!/usr/bin/env python3\nimport json, sys\npayload = json.load(sys.stdin).get(\"payload\") or {}\nprint(json.dumps({\"has_work\": bool(payload.get(\"items\"))}))\n"
  },
  "output_contract": {
    "json_schema": {
      "type": "object",
      "required": ["has_work"],
      "properties": {"has_work": {"type": "boolean"}}
    },
    "gate": {"path": "has_work", "stop_value": false, "action": "stop_flow"},
    "on_failure": "fail"
  }
}
```

### Decision Steps (`decision-step`)

When an action should be an automated judgment rather than agent work — "did
the previous step actually satisfy X?", "route this to A or B", "score this
0-3" — use a `task` action with `agent_type: "decision-step"` and a
`decision_config`:

```json
{
  "action_type": "task",
  "title": "Check the audit report is complete",
  "agent_type": "decision-step",
  "sequence_order": 1,
  "decision_config": {
    "questions": [
      {"name": "report_complete", "type": "noul",
       "instructions": "The structured audit result in the context field covers every checked dependency with an upgrade decision."}
    ],
    "threshold_policy": {"questions": {"report_complete": {"min": 0.6}}, "on_fail": "fail_task"}
  }
}
```

Rules:

- Only use `decision-step` when a decision-class model is actually available
  (e.g. a local System One model); a normal step must never carry a
  decision-class model in its `model` field — that is swapped away silently.
- `noul` questions are truth probabilities, `score` questions are level-index
  rubric positions, `choice` questions are classification (no thresholds).
- `threshold_policy` makes a low score fail the step (`fail_task`) or route
  it to review (`needs_review`); without a policy the answers are recorded as
  the step's output and the workflow always proceeds.
- Do not combine a decision step with an `output_contract` — the questions
  are the schema.

### Step 4: Define Review Criteria

Write `review_instructions` as a checklist. Include:

- Required durable outputs: links, files, PRs, docs, memories, deployment records, or run summaries.
- Rejection criteria: missing outputs, unverifiable claims, unsafe changes, or incomplete evidence.
- Any domain-specific constraints from the user's description.

### Step 5: Present a Draft Before Creating

Unless the user explicitly says to create it immediately:

1. Show a concise draft with trigger, request, actions, review checklist, and any secret/setup needs.
2. Ask for confirmation or missing values.
3. Only call `create_workflow` after the user confirms or clearly asks you to create it.

### Step 6: Create the Workflow

When creating:

1. Convert `actions` to compact JSON and pass it as `actions_json`.
2. Convert `request_template` to compact JSON and pass it as `request_template_json`.
3. For webhook workflows, require the user to provide or generate a shared secret; never invent a weak secret.
4. Call `create_workflow`.
5. Report the workflow name, trigger, workflow ID if returned, webhook endpoint if relevant, and what to test next.

## Recording Results

After creating a meaningful workflow, create or update a shared technical memory only if the workflow encodes reusable platform behavior or an important operational convention. Do not create memory for every ordinary user automation.

## Anti-Patterns

| Anti-Pattern | Why It Fails | What To Do Instead |
|---|---|---|
| Creating before the user confirms | Workflows are active runtime objects, not harmless drafts | Present a draft first unless creation was explicit |
| Vague action descriptions | Agents produce unverifiable work | Specify inputs, outputs, and evidence |
| Overusing model overrides | Makes workflows brittle and costly | Prefer daemon defaults unless a model capability is required |
| Webhook without a secret | External trigger is unauthenticated | Require a strong shared secret |
| Duplicate workflows | Causes repeated work and noisy requests | Check existing workflows before creating similar automation |
| Every action is an agent step | Pays for a full session on deterministic work and has no cheap gate | Make mechanical fetch/parse/compare/count/format work a `script` action, and put it first |
| Script gate that needs database state | The sandbox has no database access, so the gate cannot evaluate and the run fails closed | Decide gates from the trigger payload or a reachable host; use a `decision` step, not a script, when stored state is required |
