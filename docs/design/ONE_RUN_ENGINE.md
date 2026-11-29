# One run engine: one run, step and hook contract for every kind of work

**Ticket:** BOSSAPP-1514 (epic BOSSAPP-1507, workflow speed and parity). Related: BOSSAPP-1510 (streaming), BOSSAPP-1515 (a build as recorded steps), BOSSAPP-1516 (hooks and webhooks), BOSSAPP-1518 (code-version pinning), BOSSAPP-1521 (concurrency limits).
**Status:** design for review. Nothing in it is built. Migration tickets start only after the operator approves it.
**Date:** 28 November 2026. Code references are to `origin/main` at `e459e6d9f`.
**Abbreviations:** S = `engine/boss_engine/services`, K = `engine/boss_engine/kernel`, ID = `engine/boss_engine/identity`, API = `apps/api/app/main.py`, W = `apps/worker/boss_worker`.

---

## 1. Recommendation

**Grow the workflow engine we already have into the one run engine. Do not build a new one.**

1. **One contract, one module.** A new facade, `S/run_engine.py`, is the only way any kind of work starts, steps, waits, retries, is cancelled or finishes. It sits on the existing `workflow_runs` and `workflow_step_runs` tables (db/schema.sql:4534, :4568), which already carry leases, attempts, per-attempt timeouts, child runs, decisions, compensation and version pins.
2. **Every engine becomes a run kind.** A preview, a deploy, a meeting, a build and the rest each become a *system workflow* (namespace `system`, the same as the 32 YAML workflows seeded at S/workflows.py:8651) whose steps are Python **step handlers** registered by name. Their own tables (`app_previews`, `deployment_runs`, `meeting_runs`, `code_task_runs`, ...) become read models the engine writes, and then go read-only.
3. **Record results, never replay code.** A finished step's result is stored on its step row, as today (S/workflows.py:6176-6190 never re-claims a succeeded step). A resumed run starts at the first step without a recorded result. We do not adopt event-sourced replay of user code.
4. **One log, one timeline.** Every engine transition is appended to `run_events` (db/schema.sql:12114, the kernel ledger that already exists) in the *same transaction* as the state change. One timeline API reads it for every kind of work.
5. **Event-driven advance is the core loop.** A new orchestrator, built out from today's `advance_run` (S/workflows.py:5491, which only resolves waiting steps), becomes the engine's only orchestrator. This is new design. The `perf/workflow-advance-on-event` and `perf/parallel-agents` branches have no commits beyond `main` yet, so nothing here describes merged or pushed code. Every state change that can unblock a run (step done, job done, decision made, hook received, timer due, child run done) asks for an advance of that run. The 20 s tick (W/main.py:58) **keeps its 20 s floor until every wait is a hook** (phase 1, step 5). Only then does it shrink to a 60 s safety sweep that should find nothing.
6. **Governance is engine policy, not engine code.** Approvals are hooks that only a qualified person can resume. Spend caps, identity, sandbox, heavy slot and admission are checked when a step is claimed. Review gates are steps the engine refuses to skip. Audit is the log plus the existing hash chain.

**Target:** one engine and one timeline for all work by the end of phase 3 (section 8). Previews and deploys move first, then meetings, then builds as recorded steps (BOSSAPP-1515).

---

## 2. Why: what we have today

About 14 state machines, each with its own table, status words, retry rules, waits and console page:

| # | Engine | State | Advancer | Waits by |
|---|---|---|---|---|
| 1 | Workflow runs and steps | `workflow_runs`, `workflow_step_runs` (schema :4534, :4568) | `tick_per_step` (S/workflow_capability_runner.py:9167) on the worker's 20 s tick (W/main.py:58, :667) | polling `_AWAIT_TABLES` (runner :6180) |
| 2 | Jobs | `jobs` (schema :944) | W/runner.py `execute_job` (:698); claim S/jobs.py:651 | `run_after` |
| 3 | Code tasks (builds) | `code_task_runs` (schema :3645), `finalize_ctx.completed_stages` | S/code_task_service.py `run_code_task` :3598 → `_run_governed_code_task` S/governed_code_task_service.py:5792 (about 7,950 lines) | in-process |
| 4 | Meetings | `meeting_runs` (schema :3587) | S/meeting_service.py `advance_meeting_run` :1229, one `meeting.step` job per phase | job chain |
| 5 | Discovery | `discovery_runs` (schema :4162) | S/discovery_service.py `execute_discovery_job` :212 | job |
| 6 | Previews | `app_previews` (schema :3985) | S/preview_service.py `start_preview` :3496, `run_preview_attempts` :5378, `reap_previews` :4386 | polling |
| 7 | Deploy runs and rollouts | `deployment_runs` (:2021), `deployment_rollouts` (:1065) | S/delivery_pipeline.py, S/deployment_rollout_engine.py `advance_rollout_state` :49 | polling |
| 8 | Stack deploys | `stack_deployments` (:7621) | S/stack_deploy.py | job |
| 9 | Self-fix | `self_fixes` (:10270), 23 statuses (S/self_fix.py:85) | `self_fix.build` job | own |
| 10 | Agent runs | `agent_runs` (:3485), `agent_checkpoints` (:3538) | S/agent_run_worker.py `execute` :60, K/durable.py | kernel interrupts |
| 11 | Agent wakeups | `agent_wakeups` (:7469) | S/agent_wakeups.py `schedule` :172 | 60 s sweep |
| 12 | Agent processes | `agent_process_runs` (:3091) | S/agent_process.py `AgentProcessService` :315 | 30 s sweep |
| 13 | Shepherd escalations | `shepherd_escalations` (:5997) | S/shepherd_service.py `sweep` :437 | 120 s sweep |
| 14 | System findings | `system_findings` (:4083) | S/system_doctor.py `tick` :868 | 15 s tick |

What this costs us:

- **Latency.** A workflow step waits 21 s p50 for the next tick, and a decision takes 9 s p50 to resume its workflow (scratchpad latency study, 30 days, 605 steps). The job queue next to it dispatches in 0.14 s because it already uses NOTIFY and long-poll.
- **Durability holes.** A build redelivered mid-stage repeats the stage (W/runner.py:1318-1340). Only the workflow definition is pinned; a BOSS upgrade changes capability code under running work (S/workflows.py:3843-3880).
- **Fourteen ways to retry and wait.** Step backoff (S/workflows.py:296), job backoff (W/runner.py:51), kernel recovery (K/policies.py:252), git retries (S/transient_retry.py:33), the recovery agent, the lineage cap. Each engine relearns the same lessons.
- **Every new async capability touches 6-7 files** (`_AWAIT_KINDS` runner :5848, `_AWAIT_TABLES` :6180, outcomes, precheck, work stages, web icon), enforced by engine/tests/test_a_failed_step_stops_the_run.py.
- **No primitive for an outside system to resume a run.** Inbound webhooks only start runs (S/workflow_webhooks.py:1-40).
- **No single timeline.** The console polls separate pages for each engine.

---

## 3. The contract

The contract is a small Python API in `S/run_engine.py` plus the same operations over HTTP and MCP. Engines call it; nothing else writes run or step state.

### 3.1 Runs

```python
run = run_engine.start(
    kind="preview",                 # names a system workflow definition, or a product workflow key
    project_id=..., input={...},
    dedupe_key="preview:run_123",   # required; unique per project (start_run already requires it, S/workflows.py:3462)
    parent=StepRef | None,          # child run: the parent step waits on it
    actor=AuthContext,              # whose authority the run carries (section 6)
    concurrency_key="customer:42",  # optional, section 3.11
    deadline=timedelta(hours=6),    # optional whole-run deadline (new; today only per-step)
)
run_engine.cancel(run_id, reason, actor, compensate=True)   # cascades to child runs (S/workflows.py:7907)
run_engine.get(run_id); run_engine.timeline(run_id, after_seq=None)
```

A run stores `workflow_version_id` (already NOT NULL) and, new, `code_version` (section 3.10).

### 3.2 Steps with recorded results

A step handler is plain Python, registered once:

```python
@run_engine.step("preview.boot", version=1, resources="light", idempotency="keyed",
                 timeout_seconds=600, retry=Retry(max_attempts=3, initial=5, mult=2, max=300))
def boot(ctx: StepContext, inp: dict) -> dict:
    ...
    return {"url": url, "port": port}     # recorded on the step row; never recomputed
```

- `StepContext` hands the handler `run_id`, `step_id`, `iteration`, `attempt`, `max_attempts` and a stable **`idempotency_key = f"{run_id}:{step_id}:{iteration}"`** that does not change across attempts. This closes gap A19/C5: today a custom step or MCP tool gets none of these.
- The handler's return value is written to `workflow_step_runs.output` in the transaction that marks the step `succeeded`, together with a `step.completed` event. The next steps read it from there.
- Handlers are declared `pure`, `idempotent`, `keyed` or `irreversible`, the classes the kernel already uses (K/idempotency.py:98-152) and jobs use (S/durable_operations.py:88). An irreversible step whose outcome is ambiguous is parked as `unknown_outcome` and reconciled, as jobs are today (S/durable_operations.py:139-159). It is never blindly retried.
- Custom steps (MCP tool or skill) get the same context, passed as `X-BOSS-Step-Id`, `X-BOSS-Attempt` and `Idempotency-Key` (MCP `_meta` for tools).

**Where a step runs.** Handlers run in the worker, claimed through the jobs table (`kind="run.step"`, one job per ready step, `dedupe_key = step_run_id:attempt`). Short handlers declared `inline=True` (control steps, deterministic transforms under 1 s) run inside `advance_run` itself, as Vercel runs up to 3 inline steps per invocation. Nothing runs inside an API request: today a build runs inside `POST /v1/code-tasks/step` with a 7,200 s read timeout (W/control_plane.py:76).

### 3.3 Sleep

`ctx.sleep(until)` or a declarative `timer` step parks the step as `waiting` and enqueues one `run.advance` job with `run_after = until`. The existing job claim (S/jobs.py:651) wakes it on time, without a 20 s tick. `run_engine.wake(step_run_id)` ends a sleep early (today `force_complete_waiting_step`, S/workflows.py:6306).

### 3.4 Hooks and webhooks (BOSSAPP-1516)

A hook is a named wait that something else resumes with a payload.

```python
hook = ctx.create_hook(
    token="ci:repo_9:sha_abc",      # deterministic tokens allow per-entity routing; random if omitted
    schema={...},                   # JSON Schema the payload must match
    callers=CallerPolicy(...),      # WHO may resume it (required, never the token alone)
    expires_in=timedelta(days=7), retain_for=timedelta(days=30),
)
payload = ctx.await_hook(hook)      # step parks as waiting; resumes with the payload recorded as its result
url = ctx.create_webhook(hook)      # a public URL for third parties; still needs a valid signature
```

New table `run_hooks`: `id`, `run_id`, `step_run_id`, `project_id`, `token_hash` (UNIQUE while open), `schema`, `caller_policy`, `status` (open, received, expired, disposed), `expires_at`, `retain_until`. Deliveries are deduplicated on `(hook_id, delivery_id)` and recorded as `hook.received` events.

**Caller policies** (one is required; a token alone never authorises a resume):

| Policy | Who passes | Built on |
|---|---|---|
| `person` | a signed-in member who holds a named permission; separation of duties optional | `decisions.transition` (S/decisions.py:512), ID/approvals.py |
| `service_account` | a service account or API key with scope `run_hook:resume` in the project | ID/service_accounts.py, ID/api_keys.py |
| `hmac` | a sender holding a per-hook signing secret (secret backend only) | the exact scheme inbound triggers use: `X-BOSS-Timestamp`, `X-BOSS-Signature`, `X-BOSS-Delivery` (S/workflow_webhooks.py:16-30) |
| `github` / provider | a verified provider webhook (GitHub App signature, Slack signing secret) routed by token | existing GitHub and Slack verifiers |
| `internal` | BOSS itself: a job, a child run, a CI wait, the kernel | in-process call, no network |

Route: `POST /v1/run-hooks/{token}` (public, signature-checked, 202 or a configured response) and `POST /v1/runs/{id}/hooks/{hook_id}/resume` (authenticated). External SaaS events arrive through the planned intake layer (`intake_events`, docs/design/EVENTING_LLD.md §4) and resume hooks by route, so hooks reuse its dedupe, dead letter and replay instead of building another inbox.

**Every existing wait becomes a hook with an `internal` or `person` caller:** decision steps, the PRD decision (`SPEC_DECISION_KIND` in runner :6180), CI waits, child-run completion, a finished code task, a healthy deployment, kernel interrupts (K/interrupts.py). That removes the `_AWAIT_TABLES` polling entirely.

### 3.5 Parallel, race and fan-out

`parallel` + `join(all|any)`, `for_each` (≤1,000 items, concurrency ≤20) and `bounded_loop` exist (S/workflows.py:506, :957). The contract adds:

- `join: race`: the first branch to finish wins, the others are **cancelled** (cooperatively, section 3.7). Today `any` lets the losers keep running.
- **One write per fan-out.** All branch step rows and their `step.ready` events are inserted in one statement, and one `run.step` job per branch is enqueued in the same transaction, so 16 branches start in parallel off one NOTIFY.
- **What "started" means for the 16-way target** (last of 16 branches started under 2 s): the branch's step row is `running`, meaning its handler has been entered. Enqueued alone does not count. The target applies to **light** steps only: inline steps, and `run.step` jobs that need no heavy slot. A heavy branch (a build stage) counts as started when host admission accepts it. Its wait for a free slot is reported on its own as queue time and is not part of the engine's 2 s budget, because it is bounded by capacity (S/admission.py), not by the engine.

### 3.6 Child runs

`run_engine.start(..., parent=ctx.step_ref)`. The parent step parks on an `internal` hook keyed by the child run id; the child's terminal transition resolves it in the same transaction. No polling (today a parent notices on the next tick, S/workflows.py:5326-5365). `parent_run_id` and `root_run_id` already exist.

### 3.7 Cancel

`cancel(run_id)` marks the run `cancelled`, cascades to child runs (exists, S/workflows.py:7907), and sets a cancel flag that in-flight handlers see through `ctx.cancelled()` and that the process-tree stop watch already enforces for agent CLIs within about 2 s. With `compensate=True` it runs the existing compensation steps (`compensation_runs`, API:29619).

### 3.8 Timeouts

Per attempt: `timeout_seconds` (≤86,400, S/workflows.py:255), as today. New: a whole-run `deadline`, checked by `advance_run`, which fails the run `deadline` and cancels its open steps. Waits (hooks, sleeps) carry their own `expires_at`, so a hook that nobody answers fails or escalates on time (today's decision SLA, `sweep_gate_timeouts` runner :9740, becomes the hook's expiry policy: block, escalate or default).

### 3.9 Retry policy and fatal errors

One retry policy for every kind of work: `Retry(max_attempts, initial, mult, max)`, the existing step backoff (S/workflows.py:296, max_attempts 1-25, default 3). Handlers signal intent by raising:

- `RetryableStepError(retry_after=...)`: retry no sooner than that (gap C2).
- `FatalStepError`: no retry; go to the step's `on_error` path or fail the run. The existing `settled_failure` (S/model_failures.py:741), kernel `fatal` (K/errors.py) and harness infra/agent classification (S/harness_failures.py:260) map onto these two.
- Anything unclassified: retried by policy, then dead-lettered with the existing remediations (`_fail_attempt`, S/workflows.py:7393).

The lineage cap (S/lineage_cap.py:37) and the build auto-retry cap stay as policies on top: they decide whether a *new run* may start, not how a step retries.

### 3.10 Code-version pinning (BOSSAPP-1518)

Each run records `code_version = boss_engine.__version__` (engine/boss_engine/__init__.py:28) and each step row records the handler's `(name, version)`. On resume:

- same handler version: continue.
- the handler was bumped compatibly (declared `compatible_with=[1]`): continue on the new code, and note it on the timeline.
- incompatible: hold the run with a card: *resume on the old behaviour* (only where the old handler is still shipped), *migrate* (extend `migrate_run`, S/workflows.py:8417, to platform versions) or *cancel*. Never change behaviour silently.

Handlers keep their previous major version in the code base for one release, so a run waiting days on an approval resumes on what it started on.

**What pinning covers, and what it does not.** It is honest about scope, so nobody reads "pinned" as "frozen":

| Covered (versioned per handler) | Not covered (changes under a running run, recorded on the timeline) |
|---|---|
| The step handler's own code and its declared input and output shape | The agent kernel (K/), its loop and its recovery policy |
| Which handler a step names, and the handler's retry and timeout defaults | Prompts and agent instructions, unless a handler pins a prompt version itself |
| The definition version (already, `workflow_version_id`) | Model routing and the model router (S/model_router/) |
| | Capability code that is not yet a handler (everything in `_perform_capability` until it is migrated) |
| | Shared libraries the handlers call (git, sandbox, egress) |

Because an agent run is one step (section 5), pinning an agent run pins only the step that wraps the kernel, not the kernel. Every uncovered component writes its version into each step's `policy` field in `run_events` (the column exists, schema :12136), so a changed behaviour can always be traced to the version that caused it. The upgrade receipt lists runs held this way. In an HA install, per-version worker pools claim only their own `code_version` (docs/design/HA_CONTROL_PLANE.md §4.2).

### 3.11 Concurrency limits (BOSSAPP-1521)

`concurrency: {limit: N, key: "<expression over input>"}` on a definition or a step. `start` (or the step claim) takes a slot in `run_concurrency_slots (scope, key, holder_run_id)` under `SELECT ... FOR UPDATE` on a per-key row. Over the limit, the run waits as `queued` with the reason "2 of 2 runs for customer:42 are running"; it never fails. Releasing a slot on a terminal transition asks for an advance of the oldest waiter. Host admission (S/admission.py:433), the heavy slot (S/heavy_slot.py) and schedule skip/coalesce stay; they are resource limits, this is a business limit.

### 3.12 Streaming output (BOSSAPP-1510)

`ctx.stream(namespace="log"|"transcript"|"output").write(chunk)` appends to a new `run_stream_chunks (run_id, step_run_id, namespace, idx, chunk, at)` table and fires `NOTIFY boss_run_stream`. SSE `GET /v1/runs/{id}/stream?namespace=...&from=idx` serves it, resumable by index, through the same PgListener fan-out the events stream uses (S/event_stream.py). Stream chunks bypass `run_events` (as Vercel's do) so the log stays small; the log records `stream.opened` and `stream.closed`. The agent transcript (`agent_turns`, which has no NOTIFY today) becomes the `transcript` namespace of the build's steps. Chunks are bounded (8 KB each, a per-run cap, retention with the run).

### 3.13 One log and one timeline

`run_events` already exists, partitioned by month, sequenced by `run_ledger_seq`, redacted and clipped to 8 KB (K/ledger.py:1-60). The engine adds:

- columns `run_kind TEXT` and `step_run_id TEXT` (additive, `ADD COLUMN IF NOT EXISTS`);
- event kinds `run.started|completed|failed|cancelled|held|deadline`, `step.ready|claimed|started|completed|failed|retrying|skipped`, `wait.created|completed`, `hook.created|received|expired|disposed`, `stream.opened|closed`, `concurrency.queued|admitted`, `policy.refused` (budget, identity, sandbox, gate), all added to `EventKind` (K/types.py:37);
- **engine events are written in the same transaction as the state change**, not best-effort. The ledger's legacy dual-writes (llm_calls, tool_call_audit, agent_turns) stay best-effort as today.
- **Governance events also go to the hash-chained audit log, appended at commit.** The append happens at the end of the transaction, not at the start, so the per-org chain lock (ID/audit.py:476) is held only for the append. Holding that lock across a whole step transaction is the bug BOSSAPP-1456 fixed, and the engine must not bring it back. A test asserts the chain lock is never held for longer than the append.

State still lives on the run and step rows: the log is the history, not the source of truth, so nothing replays it. One timeline API serves every kind of work:

- `GET /v1/runs/{id}/timeline?after_seq=` (JSON, cursor by `seq`), and the same over SSE.
- `GET /v1/runs?kind=&status=&tag=&q=` (one runs list, the base for the epic's run tags, bulk cancel and `boss runs` CLI).
- **Authorisation is per project, on every row.** The timeline and the runs list are `@permit` routes scoped to a project. The phase-0 projection over the 14 old tables applies the same project filter to each source table: it never unions across projects and filters afterwards. A run of one project never appears in another project's list. This is enforced by the identity route matrix (apps/api/tests/identity_matrix.py) like every other route.
- The console gets one `RunTimeline` component; the build Line/Story/Logs view (apps/web/app/factory/cockpit.tsx:160), the workflow StepPath (apps/web/app/delivery-workflows-ui.tsx:2158) and the meeting room become views of it.

---

## 4. Event-driven advance becomes the engine's core

**What exists today, and what is new.** `advance_run` (S/workflows.py:5491) exists, but it only settles *waiting* steps (timers, decisions, child runs). It claims nothing and runs nothing. The ticket "steps advance on the event, not the 20 s tick" describes the target. Its branch, `perf/workflow-advance-on-event`, and the fan-out branch `perf/parallel-agents` have no commits beyond `main` yet. So the orchestrator below is **new design**: it grows today's `advance_run` and absorbs the per-run part of `tick_per_step` (runner :9167). It must stay compatible with whatever those two branches land first. Whichever lands first becomes the code this section is reconciled against.

The orchestrator follows five rules.

1. **One orchestrator per run at a time, without deduping forever.** The obvious key, `dedupe_key = "advance:" + run_id` on the existing unique index, is wrong. `uq_jobs_project_dedupe` (schema :981) has no status filter, and `enqueue_job` is `ON CONFLICT DO NOTHING` that returns the old row (S/jobs.py:318-362). After the first advance finished, every later request would be swallowed and the run would never advance again. The design uses two parts instead:
   - a **new partial unique index** `uq_jobs_run_advance ON jobs (project_id, dedupe_key) WHERE kind = 'run.advance' AND status IN ('queued','failed_retryable')`. At most one advance is *waiting* per run, and a new one can be queued while one is *running*. The existing index keeps covering every other kind; `run.advance` jobs use a key namespace it does not cover (the general index gains `AND kind <> 'run.advance'` in the same migration);
   - a **re-advance flag** `workflow_runs.advance_requested_at`. Every settle sets it in its own transaction. Before it exits, the orchestrator re-reads the flag under the run's row lock: if a settle happened after it started, it loops again instead of exiting. A settle that lands while an advance is running is therefore never lost, even if it could not queue a second job.

   The job's `fence_epoch` (schema :989) fences the orchestrator's writes, so a stale orchestrator commits nothing. This is the single-writer rule Vercel enforces with its in-band fence, built from parts BOSS already has. A test covers the case: run A advances, finishes, and a later settle must advance it again. That is exactly the case the naive key breaks.
2. **Every settle asks for an advance, in the same transaction.** The trigger can be any of these:
   - a step completed;
   - a job completed;
   - a decision decided;
   - a hook received;
   - a child run reached a terminal state;
   - a timer came due;
   - a concurrency slot was freed.
3. **One hop at most, so the 250 ms target is reachable.** Two job hops per step (settle → `run.advance` job → `run.step` job) cost about 2 × 150 ms of claim latency plus the commits, which leaves no room under a 250 ms p50. So:
   - **Inline advance after commit.** The process that commits a settle runs `advance_run` itself straight after the commit. This uses an after-commit hook, as S/agent_run_worker.py `_after_commit` (:123) already does. The queued `run.advance` job is only the crash backstop: if the inline advance ran, the backstop finds nothing to do and exits.
   - **Light steps run inline in the advance.** Control steps, deterministic transforms and handlers declared `inline=True` (expected to finish under 1 s, with no heavy slot and no sandbox) execute inside the orchestrator's loop, with up to 4 at once in parallel.
   - **Only heavy or long steps take a job hop** (`run.step`, one hop: about 150 ms claim, already measured).

   So a light step boundary costs one commit plus the inline advance, with no queue hop. A heavy step boundary costs one hop. The step-to-step target (p50 < 250 ms, p99 < 1 s) is stated for light steps. Heavy steps are measured from "ready" to "admitted".
4. **Loop until nothing is ready.** `advance_run` processes control steps and inline handlers and enqueues `run.step` jobs for the rest. It returns only when nothing more is ready and the re-advance flag is clear. Today `tick_per_step` claims at most one step per run per tick.
5. **Linger (optional).** After enqueueing background steps, the orchestrator may linger up to 2 s on the event hub for a result. A step that finishes inside that window then continues without a new hop. This is an optimisation, and it is kept only if measurement shows it helps.

**The tick keeps its 20 s floor until every wait is a hook.** Until phase 1 step 5 lands, async capabilities (builds, previews, deploys, CI, meetings) are noticed only by polling `_AWAIT_TABLES` (runner :6180) on the tick. Stretching the tick to 60 s before then would make those waits *slower* (20 → 60 s). So the order is:
- the inline advance lands first, which fixes step-to-step;
- internal hooks then replace each `_AWAIT_TABLES` entry;
- only when the table is empty does the tick become a 60 s safety sweep.

From then on the sweep looks for runs with a ready step or a set re-advance flag and no queued advance. It advances them and counts each one as `engine.sweep_found_work`. A non-zero count is a bug and raises a system finding (S/system_doctor.py).

---

## 5. Every engine mapped onto the contract

| Engine | Run kind | Steps (recorded results) | Waits become | Stays outside the engine |
|---|---|---|---|---|
| Workflow runs | product key | as today | decisions → `person` hooks; async capabilities → `internal` hooks | nothing |
| Jobs | none: jobs are the **carrier** that delivers `run.advance` and `run.step` | | | the jobs table, leases, fencing, DLQ |
| Previews | `preview` | allocate port and sandbox → build → boot → health check → verify | approval (S/preview_approval.py) → `person` hook; TTL → run deadline; reap → cancel | the preview proxy and process supervision |
| Deploy runs and rollouts | `deploy` | plan → policy check → approve → apply → health check → (rollback as compensation) | approval → `person` hook; health → `internal` hook | Resource Plane apply internals |
| Stack deploys | `stack_deploy` | parse → approve → apply per service → health | as deploy | |
| Meetings | `meeting` | research → round1 (seats in `parallel`) → round2 → synthesis → draft → finalize → PRD decision | PRD approval → `person` hook | the seat prompts |
| Code tasks (builds) | `build` | workspace → design → plan → review_plan → write_tests → implement → checks → review → repair rounds → PR (BOSSAPP-1515) | approvals, merge decision, CI → hooks | the agent CLI session inside each step |
| Discovery | `discovery` | signal_sweep → synthesize → vet → shape → gate | gate → `person` hook | |
| Self-fix | `self_fix` | diagnose → reproduce → fix (child `build` run) → check → review → install | approval → hook | the 23 statuses become step names plus a projection |
| Agent runs (kernel) | `agent` | **one step** whose body is the kernel loop; kernel super-step checkpoints (K/durable.py) stay as the step's inner checkpoints | kernel interrupts (approval, question, person, unknown_outcome; K/interrupts.py) → hooks | the kernel itself |
| Agent wakeups | none: a wakeup is a **trigger** that calls `start` or resumes a sleeping `agent` run | | `sleep` | |
| Agent processes | `agent_process` | the process spec's stages | handoffs → `internal` hooks | |
| Shepherd escalations | none: Shepherd is a **supervisor** that reads the timeline and starts `recovery` runs | | | the judge |
| System findings | none: the doctor is a **supervisor**; its repair actions become `system_repair` runs | | | the detectors |
| Schedules, webhook triggers, event subscriptions | triggers, unchanged | | | |

Three engines are not runs and should not pretend to be: jobs (the delivery mechanism), and Shepherd and the system doctor (supervisors that watch runs and start new ones). Agent wakeups are triggers. That leaves 10 kinds of run on one engine.

**Why the agent kernel stays inside one step.** The kernel already records each tool call and model turn (K/durable.py, a `started` row before a write tool runs) and resumes without redoing them (K/loop.py:281-355). Splitting each model turn into an engine step would double the writes for no new guarantee. The engine sees the agent run as one long step with heartbeats and stream output; its interrupts surface as hooks so a person resumes an agent the same way they resume anything else.

---

## 6. How governance is preserved

Governance stops being re-implemented per engine and becomes checks the engine runs at fixed points. A check that refuses writes a `policy.refused` event and parks the step with a reason; it never fails silently.

| Control | Where the engine enforces it | Existing code reused |
|---|---|---|
| **Approvals** | A `person` hook. Resume goes through `decisions.transition` with separation of duties and the human-session check. A requester cannot approve their own step. Delegates and SLA expiry work as today. | S/decisions.py:512, ID/approvals.py, ID/approval_delegations.py, `sweep_gate_timeouts` (runner :9740) |
| **Budgets** | At claim of every step that may spend: quote → reserve; consume on completion; over the cap the step parks as `budget_wait` (pause or ask, per project setting). Scoped budgets (org, project, agent, workflow) are checked per step, not once per run. | S/scoped_budgets.py:424 `reserve_refusal`, S/budget.py:192, S/spend_limits.py |
| **Identity** | A run carries the starter's authority. Each step runs with a run token minted for that step (passport, OBO, DPoP-bound) and the authority is re-checked at every resume, the rule webhook triggers already follow (S/workflow_webhooks.py:33-40). | ID/tokens.py:282 `mint_run_token`, ID/passports.py, ID/delegation.py |
| **Sandbox and egress** | A handler declares its substrate (`local_subprocess`, `microvm`, `none`). The engine refuses a handler that asks for a write tool outside a sandbox. The per-run egress allowlist is attached per step. | S/sandbox.py, S/run_egress.py, ID/egress_rules.py |
| **Heavy slot and admission** | A handler declares `resources="heavy"`; its `run.step` job goes through host admission at claim, as builds do today. Light stages give the slot back as today. | S/admission.py:433, S/heavy_slot.py, S/jobs.py:651 |
| **Review gates** | Steps whose capability is `is_gate` (S/workflow_capabilities.py:37) cannot be skipped, force-completed or migrated past without a recorded waiver decision. | S/review_panel.py, S/mutation_gate.py, S/ci_gate.py, waivers |
| **Lineage cap and auto-retry cap** | A policy on `start` for runs that are retries of a failed run. | S/lineage_cap.py:37 |
| **Audit** | Every transition is in `run_events`. Governance events (approval, waiver, budget override, cancel by a person, version migration) are also written to the hash-chained audit log. | ID/audit.py:433, `verify_chain` :598 |
| **Test runs** | `mode='test'` runs refuse live effects unless listed in `allow_live`; pins replace step results. Unchanged, now available to every kind. | S/workflow_test_runs.py |

---

## 7. Alternatives considered

| Option | Why not |
|---|---|
| **A. A brand-new engine with fresh `runs`, `steps`, `hooks` tables** | Cleaner names, but it re-implements leases, attempts, child runs, compensation, version pins, migration, test runs and their tests (about 43 workflow test files) and leaves two engines during the move. Growing the existing one keeps every guarantee we already ship. |
| **B. Event-sourced replay (Vercel, Temporal)** | Requires deterministic user code and replay of a growing log; BOSS steps are model calls and side effects. Recording results gives the same "never redo a finished step" guarantee without determinism rules. Rejected by the brief. |
| **C. Adopt Temporal or another external engine** | A second database and service on 16 GB laptops, a new operational burden for self-hosters, and governance would have to be rebuilt as interceptors. BOSS stays Postgres-only. |
| **D. Keep the 14 engines; build only a unified timeline view over their tables** | Cheap and useful as phase 0 (we do it), but it fixes none of latency, retries, hooks, pinning or durability. |
| **E. Make every model turn and tool call an engine step** | Doubles writes; the kernel already gives per-call durability. Kept inside one step (section 5). |

---

## 8. Migration plan, in small shippable steps

Each step ships alone, behind a per-kind flag `BOSS_RUN_ENGINE_<KIND>=1`, with the old path still working until the flag's default flips.

**What happens to in-flight work when a flag flips.** The flag is read once, at `start`, and stamped on the run (`engine_path = legacy | engine`). Flipping it affects only new runs:
- Runs already in flight on the legacy path **drain** on that path to completion. The legacy advancer stays in the code until no run of that kind has `engine_path = legacy` (the upgrade receipt counts them).
- An operator may instead **migrate** a legacy run that is paused or waiting. A per-kind adapter maps its legacy state (for example `app_previews.status`, `meeting_runs.state`) onto step rows with recorded results, through the same snapshot-and-rollback path as `migrate_run` (S/workflows.py:8417).
- A run is never switched mid-step. Flipping back works the same way in reverse.
- Test, per kind: start runs on legacy, flip, start runs on the engine. Both finish. A legacy run migrated while waiting resumes at the right step without repeating a finished one. Flipping back leaves engine runs running.

**Phase 0: contract and timeline (no engine moves yet)**
1. `S/run_engine.py` facade over the existing workflow functions (`start_run`, `claim_step`, `complete_step`, `fail_step`, `cancel_run`), plus the step-handler registry. No behaviour change.
2. `run_events` gains `run_kind` and `step_run_id`; the workflow engine writes `run.*`/`step.*` events in-transaction.
3. `GET /v1/runs/{id}/timeline` and `GET /v1/runs`, first as a read projection over the existing tables of all 14 engines (option D), so the console gets one timeline early.
4. The orchestrator (section 4) lands: inline advance after commit, light steps inline, `run.advance` backstop jobs on the new partial unique index with the re-advance flag. **The tick stays at 20 s.**

**Phase 1: previews and deploys** (small, self-contained, already "awaited" by workflows, and the most painful polling today)
5. `run_hooks` + caller policies + `POST /v1/run-hooks/{token}` (BOSSAPP-1516). Internal hooks replace **every** `_AWAIT_TABLES` entry (previews, deploys, CI, builds, meetings, discovery, decisions), starting with `preview` and `deployment`. The security review of the public route happens here. Only when the table is empty does the tick become the 60 s safety sweep, with its counter.
6. Previews as the `preview` run kind. `app_previews` is written by the engine as a projection; reads unchanged.
7. Deploy runs, rollouts and stack deploys as `deploy`/`stack_deploy`. Rollback is compensation.
8. Old tables for these two read-only for writers outside the engine (a DB trigger refuses writes not tagged by the engine), meeting the ticket's acceptance ("one engine migrated end to end with its old table read-only").

**Phase 2: meetings**
9. `meeting` run kind; seats as `parallel` branches; PRD approval as a `person` hook. Drops the `meeting.step` job chain.
10. Streaming (BOSSAPP-1510) for meeting and workflow pages; their polling removed.

**Phase 3: builds as recorded steps (BOSSAPP-1515)**
11. Extract stages from `_run_governed_code_task` one at a time into handlers, starting at the edges (workspace prep, PR open), keeping `finalize_ctx` as the shared context read through `run_payload.lean_finalize_ctx`. Each extraction is its own PR with a kill-mid-stage test.
12. Builds run in the worker as `run.step` jobs, not inside `POST /v1/code-tasks/step`.
13. Code-version pinning (BOSSAPP-1518) and concurrency limits (BOSSAPP-1521) on the engine.

**Phase 4: the rest**
14. Discovery, self-fix, agent processes; agent runs expose interrupts as hooks; wakeups become triggers; Shepherd and the doctor read the timeline.
15. Remove the dead advancers and their sweep intervals from W/main.py.

---

## 9. Risks

| Risk | Mitigation |
|---|---|
| Write amplification: one event per transition on every engine | Events are small (≤8 KB, one sequence, monthly partitions already dropped by S/ledger_retention.py). Fan-out writes are batched. Measure rows/run before and after on the scripted engine. |
| Advance storms (many settles per second on one run) | At most one *waiting* advance per run (partial unique index), plus the re-advance flag so a settle during a running advance is never lost; the orchestrator loops until idle. |
| Long-running handlers hold a job slot (builds today hold one for up to 5,400 s) | Same as today; phase 3 splits a build into stages so a slot is held per stage, and the heavy slot already returns between light stages. |
| Extracting the 7,950-line build function regresses builds | One stage per PR, scripted-engine conformance run for each, kill-mid-stage test for each, old path behind the flag until the full set lands. |
| Hooks open a public route | Caller policy required; HMAC with timestamp and dedupe; rate limit per token; security review before release; tokens hashed at rest. |
| Pinning holds runs after an upgrade and annoys people | Compatible bumps continue; the card offers migrate or cancel in one click; the upgrade receipt lists held runs. |
| Memory on 16 GB laptops | No new long-lived caches. The orchestrator reads lean columns (`run_payload.lean_finalize_ctx`), not whole contexts; stream chunks are capped. Check scripts/memory-budget.sh for any new thread. |

---

## 10. Test strategy

- **Contract conformance suite** (`engine/tests/test_run_engine_contract.py`): one test per primitive (start dedupe, step result recorded once, idempotency key stable across attempts, sleep wakes on time, hook resumes, unauthenticated hook refused, race cancels the loser, child completion releases the parent, cancel cascades, deadline, retry-after, fatal, version hold, concurrency queue), run against the scripted engine (S/scripted_engine.py) so it needs no model and behaves the same on every engine.
- **Every run kind runs the suite.** A generated test walks the handler registry and fails if a kind lacks a conformance case, the way engine/tests/test_a_failed_step_stops_the_run.py enforces `_AWAIT_TABLES` today.
- **Kill tests:** kill the worker mid-step and the API mid-advance for each migrated kind; assert no finished step repeats and the run completes.
- **Latency tests** (from the epic): 6-step no-op workflow step-to-step p50 < 250 ms, p99 < 1 s; hook resume < 500 ms; 16-way fan-out last branch started < 2 s. Numbers go in each PR body and into the latency budget script that gates releases.
- **Governance tests:** requester cannot resume their own approval hook; a step over budget parks; a write handler outside a sandbox is refused; a gate cannot be force-completed without a waiver.
- **Advance correctness:** an advance requested after a previous advance finished still runs (the forever-dedupe case); a settle during a running advance is picked up by the re-advance flag; at most one advance waits per run.
- **Flag flips:** per kind, legacy runs drain, waiting runs migrate without repeating a finished step, and flipping back leaves engine runs running (section 8).
- **Audit lock:** the per-org chain lock is held only for the append at commit.
- **Safety-sweep counter** stays at zero across the whole suite (once the sweep exists, after phase 1 step 5).
- Run only the tests a change touches during development; the full suite once before merge (house rule).

---

## 11. Open questions for the operator

1. **Naming.** Keep the `workflow_runs`/`workflow_step_runs` table names (no migration risk), or rename to `runs`/`step_runs` with views for the old names? This design assumes we keep them.
2. **Agent runs as one step.** Agree that the kernel stays inside one engine step, rather than every model turn being an engine step?
3. **Old-version handlers.** How many releases back must a step handler stay shipped so a held run can resume on its original behaviour: one release, or until no run is pinned to it?
4. **Hook retention.** Default retention for hook tokens after a run ends (proposed 30 days) and payload retention (proposed: with the run).
5. **Public webhook responses.** Should a hook's public URL be allowed to return a custom response body (for providers that need a challenge), or fixed 202 except for named providers?
6. **Order after phase 1.** Meetings before builds as proposed, or builds first because the mid-stage redo costs the most?
7. **Old tables.** Once a kind is migrated, keep its old table as a projection forever (no console or API change) or move readers to the timeline and drop it after two releases?
8. **Sweep floor.** Agree the tick keeps its 20 s floor until every wait is a hook (phase 1 step 5), even though that delays the move to a 60 s sweep?
