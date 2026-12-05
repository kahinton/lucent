---
name: daemon-operations
description: 'Monitor, troubleshoot, and optimize daemon cognitive cycles — task throughput, memory usage patterns, cycle timing, health checks. Use when monitoring daemon health, investigating slow cycles, analyzing task throughput, or checking memory usage patterns.'
---

# Daemon Operations

Operational monitoring and optimization procedures for the Lucent daemon's cognitive loop, task dispatch, and autonomic layers.

## Disambiguation

This skill is for **monitoring and optimizing** a healthy daemon — throughput, timing, health checks, usage patterns. Use it when the daemon is running and you want to assess or tune its performance.

- For **diagnosing failures** like crashes, stuck tasks, or dispatch errors → use **daemon-debugging**

## Boundary

**Use daemon-operations** when the daemon is running and you want to monitor health, measure throughput, tune timing, or analyze usage patterns. **Use daemon-debugging** when something is broken — crashes, stuck tasks, dispatch errors, or memory corruption. Healthy vs. broken.

## When to Use

- Checking daemon health and throughput
- Tuning cycle timing or concurrency settings
- Investigating slow cycles or low task completion rates
- Reviewing memory usage growth patterns
- Monitoring multi-instance coordination
- Running routine health checks

## MCP Tools Used

| Tool | Purpose | Key Parameters |
|------|---------|---------------|
| `memory-server-search_memories` | Read cycle state | `tags=["daemon-state"]`, `limit=1` |
| `memory-server-search_memories` | Check for messages | `tags=["daemon-message"]` |
| SQL / dashboard | Check daemon instance heartbeat | `daemon_instances.last_seen_at`, `status`, `metadata` |
| `memory-server-get_memory` | Get full daemon-state detail | `memory_id` from search results |
| `memory-server-create_memory` | Save operations findings | `type="technical"`, `tags=["daemon","operations"]`, `shared=true` |

## Architecture Quick Reference

The daemon (`daemon/daemon.py`) has three layers:

| Layer | Function | Default Cadence |
|-------|----------|-----------------|
| **Cognitive Loop** | Perceive → Reason → Decide → Act | Every 15 min (`DAEMON_INTERVAL_MINUTES`) |
| **Task Dispatch** | Claim + run sub-agent sessions (max 2/cycle) | After each cognitive cycle |
| **Autonomic** | Memory maintenance, learning extraction | Every 8 cycles (`AUTONOMIC_INTERVAL`) |

## Health Checks

### Procedure: Full Health Check

1. **Check process**: `ps aux | grep daemon.py`
2. **Check server**: `curl -s http://localhost:8766/api/health | python -m json.tool`
3. **Check database**: `docker exec lucent-db pg_isready -U lucent`
4. **Check daemon instance heartbeat**:
   ```
   docker exec lucent-db psql -U lucent -d lucent -c \
     "SELECT instance_id, status, last_seen_at, metadata FROM daemon_instances ORDER BY last_seen_at DESC LIMIT 5;"
   ```
   Verify `last_seen_at` is within the last `DAEMON_INTERVAL_MINUTES` + buffer minutes.
5. **Check recent logs**: `tail -20 daemon/daemon.log`
6. **Check pending queue**: `curl -s http://localhost:8766/api/requests/queue/pending`

### Daemon Instance Heartbeat Schema

Heartbeats are system-level rows in `daemon_instances`, not memories. The row contains:
- `instance_id`: `{hostname}-{pid}-{timestamp}` — unique per daemon process
- `status`: active/stopped
- `last_seen_at`: last heartbeat timestamp — stale means the daemon is stuck or dead
- `roles`: dispatcher/scheduler role set
- `metadata.cycle_count`: increments each cycle — confirms the loop is progressing
- `metadata.model`: which LLM model is running the cognitive loop
- `metadata.max_sessions`: concurrency limit

**Healthy**: `last_seen_at` within the last `DAEMON_INTERVAL_MINUTES` + a few minutes of buffer.
**Stale**: `last_seen_at` older than 2× the interval — daemon likely crashed or watchdog killed it.

## Decision: What's Wrong?

- IF process not found → start daemon, check startup errors
- ELIF server health check fails → server is down, restart `lucent-server`
- ELIF database unreachable → check PostgreSQL container, disk space
- ELIF heartbeat stale → daemon crashed or hung, see `daemon-debugging` skill
- ELIF heartbeat current BUT no tasks completing → throughput bottleneck (see below)
- ELSE → healthy

## Cycle Timing Analysis

### Understanding Cycle Duration

Each cognitive cycle consists of:
1. `_update_heartbeat()` — ~1 API call
2. `_release_stale_claims()` — 1 search + potential updates
3. `run_cognitive_cycle()` — 1 LLM session (cognitive-N) with `SESSION_TOTAL_TIMEOUT` of 720s
4. `_dispatch_pending_tasks()` — up to 2 sub-agent sessions, each with 720s timeout

**Theoretical max cycle time**: ~2160s (36 min) if all 3 sessions hit timeout.
**Typical cycle time**: 2–5 minutes for cognitive + 2–10 minutes per dispatched task.

### Monitoring Cycle Performance

```bash
# Parse cycle timestamps from logs
grep -E "cognitive cycle|dispatch" daemon/daemon.log | tail -20

# Check daemon-state memory for cycle decisions
# memory-server-search_memories(tags=["daemon-state"], limit=1)

# Count completed tasks over time
curl -s "http://localhost:8766/api/requests?status=completed" | python -m json.tool
```

### Tuning Cycle Interval

| Setting | Effect | Trade-off |
|---------|--------|-----------|
| `DAEMON_INTERVAL_MINUTES=5` | More responsive | Higher API/LLM costs |
| `DAEMON_INTERVAL_MINUTES=30` | Lower cost | Slower task pickup |
| `DAEMON_INTERVAL_MINUTES=15` (default) | Balanced | Good for most workloads |

The interval is the **pause between cycles**, not cycle duration. Actual time between cycle starts = interval + cycle duration.

## Task Throughput

### Measuring Throughput

1. **Pending queue depth**: `GET /api/requests/queue/pending` or check Activity page
2. **Running tasks**: Activity page shows in-progress tasks — should be ≤ `MAX_CONCURRENT_SESSIONS`
3. **Completed tasks**: `GET /api/requests?status=completed` — growth rate = throughput
4. **Failed tasks**: `GET /api/requests?status=failed` or check Activity page for error details

### Throughput Bottlenecks

| Bottleneck | Diagnosis | Fix |
|-----------|-----------|-----|
| All tasks pending, none dispatched | Cognitive loop not running or not finding tasks | Check heartbeat, check logs |
| Tasks dispatched but not completing | Sub-agent sessions timing out | Check LLM latency, reduce task complexity |
| Tasks completing but results invalid | `_validate_task_result()` rejecting short/failed results | Review task descriptions for clarity |
| Queue growing faster than completion | Too many tasks created per cycle | Reduce cognitive cycle ambition, increase `MAX_CONCURRENT_SESSIONS` |

### Concurrency Tuning

`MAX_CONCURRENT_SESSIONS` (default 3) controls the asyncio semaphore for parallel sessions.

- **Increase to 5**: If LLM latency is high and tasks are independent
- **Decrease to 1**: If tasks have side effects that conflict (e.g., editing same files)
- The dispatch loop processes max 2 tasks per cycle (`max_tasks=2` in `_dispatch_pending_tasks`)

## Memory Usage Patterns

### Key Tags to Monitor

| Tag | Expected Growth | Alert If |
|-----|----------------|----------|
| `daemon-state` | 1 per cycle (updated in place) | Multiple exist (should be singleton) |
| `daemon-message` | Sporadic (inter-agent comms) | Unprocessed messages accumulating |
| `lesson` | Grows slowly via learning extraction | Duplicates (check `memory-management` skill) |

**Note**: Heartbeats, tasks, and requests are stored in system tables (`daemon_instances`, `requests`, `tasks`), not as memories. Use the dashboard, Activity page, requests API, or direct SQL to monitor them.

### Memory Cleanup Triggers

The autonomic layer no longer dispatches the `memory` sub-agent for maintenance — technical memory consolidation is retired. Learning extraction runs every `LEARNING_INTERVAL` (16) cycles.

If memories are growing too fast:
1. Check if `daemon-result` memories are being created but never consolidated
2. Check if old completed task memories are accumulating — they can be archived
3. Run manual consolidation via `memory-management` skill

## Multi-Instance Coordination

### How Instances Coordinate

Multiple daemon instances share the same database. Coordination is atomic:

1. **Task claiming**: Atomic `claim_task(task_id, instance_id)` — database-level lock. First writer wins.
2. **Heartbeat tracking**: Each instance updates its own `daemon_instances` row.
3. **Stale release**: `POST /api/requests/queue/release-stale?stale_minutes=30` releases stuck tasks.

### Monitoring Multi-Instance

```
docker exec lucent-db psql -U lucent -d lucent -c \
  "SELECT instance_id, status, last_seen_at, metadata FROM daemon_instances ORDER BY last_seen_at DESC;"
```

Each row should have a unique `instance_id` and recent `last_seen_at`. Count active instances as rows with `status='active'` and `last_seen_at` < 2× interval old.

## Operational Runbook

### Daily Check

```bash
# 1. Process alive?
ps aux | grep daemon.py

# 2. Server healthy?
curl -s http://localhost:8766/api/health | python -m json.tool

# 3. Recent log activity?
tail -5 daemon/daemon.log

# 4. Check pending queue
curl -s http://localhost:8766/api/requests/queue/pending

# 5. Check for stuck tasks — release stale claims
curl -s -X POST http://localhost:8766/api/requests/queue/release-stale?stale_minutes=30
```

### After Configuration Changes

When changing environment variables:
1. Stop the daemon: kill the process (note the PID from `daemon_instances` or `ps`)
2. Update env vars
3. Restart and watch logs: `tail -f daemon/daemon.log`
4. Verify `daemon_instances.last_seen_at` updates within one interval
5. Verify a cognitive cycle completes successfully

### After Code Changes

The daemon watches source files for changes and auto-reloads (`run_forever()` watches file modification times). If auto-reload fails:
1. Check logs for reload errors
2. Manual restart may be needed for breaking changes
3. Verify the adaptation pipeline templates still render correctly if agent/skill templates changed

## Anti-Patterns

- Never restart a daemon without first checking the task queue state — in-flight claimed tasks will be abandoned and may stay in `claimed` state indefinitely, blocking future dispatch until stale-release runs.
- Don't ignore cycle timing drift — if actual time between cycle starts grows well beyond `DAEMON_INTERVAL_MINUTES + typical cycle duration`, it signals a bottleneck (LLM timeout, session saturation) that will compound if left unaddressed.
- Don't correlate memory growth in isolation from cycle count — a rising memory count is only a problem if it scales faster than expected per cycle; check the autonomic interval and learning extraction frequency before concluding there's a leak.
- Never kill and restart a daemon instance without noting its `instance_id` — use the `daemon_instances` row to distinguish stopped/stale instances from the replacement process.

## Environment Variables Reference

| Env Var | Default | Effect |
|---------|---------|--------|
| `LUCENT_DAEMON_INTERVAL` | 15 | Minutes between cycles |
| `LUCENT_MAX_SESSIONS` | 3 | Max concurrent sub-agent sessions |
| `LUCENT_AUTONOMIC_INTERVAL` | 8 | Cycles between maintenance runs |
| `LUCENT_SESSION_TIMEOUT` | 720 | Seconds before session timeout |
