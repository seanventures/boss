# High-availability control plane and a Kubernetes chart

**Ticket:** BOSSAPP-1524 (epic BOSSAPP-1507). Related: BOSSAPP-1514 (one run engine, docs/design/ONE_RUN_ENGINE.md), BOSSAPP-1515 (a build as recorded steps), BOSSAPP-1518 (code-version pinning).
**Status:** approved by the operator 2026-11-29. Section 9 records the operator's decisions. Install-wide model slots and per-worker light admission (#392) and the event-driven advancer (#395) have merged since the first draft. The rest is still to be built.
**Date:** 28 November 2026. Code references are to `origin/main` at `87aeab7f1` (re-checked 29 November 2026 after #392-#396 merged).
**Abbreviations:** S = `engine/boss_engine/services`, ID = `engine/boss_engine/identity`, API = `apps/api/app/main.py`, W = `apps/worker/boss_worker`, C = `scripts/install/community-compose.yml`.

---

## 1. Recommendation

**Run BOSS as three roles on one external Postgres: stateless API replicas, node-affine executors, and one leased scheduler. Make every piece of local state either shared through Postgres or owned by a named node that is alive.**

0. **A deployment profile, not an edition.** HA is Community, switched by `BOSS_DEPLOYMENT_PROFILE=ha` (default `single`, section 3.12). **Minimum topology (operator decision): two nodes and a managed Postgres.** Each node runs one API process and one executor process; larger deployments split the roles across more nodes.
1. **API replicas (2 or more) serve HTTP only.** No build, deploy or preview runs inside an API request or an API thread. They sit behind a load balancer and any replica can serve any request.
2. **Executors (1 to N) run the work.** An executor is the worker loop plus the build runtime (agent CLIs, sandbox, previews) on one node. It claims jobs through the existing lease and fence (S/jobs.py:651-725), runs them locally, and owns the local resources it starts. Builds move out of the 2-hour `POST /v1/code-tasks/step` request into the executor.
3. **One scheduler at a time.** The periodic ticks (today every worker runs every tick, W/main.py:690) run under a database lease per tick family, so two replicas never double-run a sweep.
4. **A node registry.** Every process registers a node row with a heartbeat. Anything that owns a local process, port, container or directory records its node, and reapers act only on rows of nodes that are dead.
5. **Shared state goes through Postgres** (limits, caches, capacity), with Redis optional, never required.
6. **Work survives the node and a lost node stops itself.** Completed build stages are checkpointed off the node (a BOSS git ref or the object store), so a reclaimed build redoes only the stage that was in flight. An executor that cannot renew its leases for 30 s stops all its work, because database fencing alone does not stop a `git push` (§3.10, §3.11).
7. **A Helm chart** with external Postgres (and optional Redis), API autoscaling on CPU, executor autoscaling on queue depth, and **one executor pool per BOSS version** so in-flight runs finish on the code they started on.
8. **A failover test in the release gate** for the HA profile: kill an API replica, an executor and the scheduler mid-build; the work finishes with no lost or repeated step and no doubled spend.

The core is already multi-instance safe: job claim uses `FOR UPDATE SKIP LOCKED` with reclaim in the same query, heartbeats and completion are token-fenced (S/jobs.py:1757), runs carry `fence_epoch` with owner-token writes (S/run_fencing.py:80-160), sessions and auth challenges are in Postgres (`identity_sessions`, schema :8333; ID/authn_support.py:385), NOTIFY is cluster-wide, and SSE replay reads the database (S/event_stream.py:418-467). The work is the long list of single-instance assumptions around that core (section 2).

---

## 2. Inventory of single-instance assumptions

Every row was found in code. "Breaks" means what happens with two API replicas or two workers today.

### 2.1 Background work that would double-run or interfere

| Assumption | Where | Breaks | Fix |
|---|---|---|---|
| The process reaper closes `owned_resources` rows of **another node**, assuming it was a replaced container | S/resource_reaper.py:61-80 (comment :75-76) | Replica A closes replica B's live rows within a minute | Release only rows of **dead** nodes (node registry, §3.4) |
| Boot fails **every** running deployment install-wide ("a restart abandons" its thread) | S/delivery_pipeline.py:859-886, called at API:1739; deploys run in an API thread (the docstring at :859-862) | Starting a second replica fails the first replica's live deploys | Deploys become leased executor jobs (one run engine kind `deploy`); boot sweep limited to dead nodes |
| Boot fails all running in-process discoveries | S/discovery_service.py:443-475, called at API:1745 | Same | Research always runs as a job |
| Preview reconcile and reap check `os.kill(pid, 0)` / `docker inspect` locally for **every** running preview | S/preview_service.py:4140, :4265-4300, :4386-4410; API:1729 | Previews on another node marked stopped; a local unrelated pid can be signalled | `app_previews.node_id`; each node reconciles only its own |
| System doctor writes the install-wide `system_state['degradation']` from **local** signals | S/system_doctor.py:897-902, :1450 | Last writer wins | Per-node level + an aggregate rule |
| storage_watch, skill_sources sync: no lock | S/storage_watch.py:741, :794; S/skill_sources.py:578-596 | Duplicate incidents or versions | Scheduler lease |
| CLI login refreshers use `flock` on the CLI-home volume | S/claude_login.py:425; S/codex_login.py:267 | flock does not span hosts | Advisory lock, one refresher lease |
| Boot schema application has a lock timeout but no advisory lock | engine/boss_engine/db.py:642-705 | Two replicas apply DDL at once | Migrations as a separate job under an advisory lock (§5.4) |
| **Worker ticks are per-process timers with no leader** | W/main.py:51-83 intervals, `_run_background_sweeps` :684, main loop :948-967 | Every tick runs N times | Scheduler lease per tick family (§3.3) |
| Agent wakeups are found by a plain `SELECT` with no lock | S/agent_wakeups.py:300-311, `run_due` :465 | **A wakeup turn runs twice and spends twice** | `FOR UPDATE SKIP LOCKED` + advance `next_wake_at` in the same transaction |
| Health sweep, Shepherd watch and autopilot, metatron watch, factory flow, process manager, focused agents, servers tick: conditional updates only | W/main.py loop | Probably duplicate work | Scheduler lease |
| **The worker id is hard-coded** | C:887 `BOSS_WORKER_ID: community-worker-1`; default `worker-local` (W/config.py:22) | Scaled workers share an id | Id from pod or host name |
| Workflow step heartbeat is fenced by `lease_owner = worker_id` only, no token | S/workflows.py:6315-6320 | Two workers with one id can both heartbeat | Unique ids + a lease token as jobs have |

**The workflow advancer (#395) is already multi-replica safe**: one pass per run across processes under `pg_try_advisory_xact_lock`, steps held `FOR UPDATE` while executing, and `reclaim_dead` uses `SKIP LOCKED` to tell a dead advancer from a live one (S/workflow_advancer.py:21, :507, :629). Its one HA gap is placement: slow steps execute on API-process threads. In the HA profile the advancer runs on executors, or heavy steps go to `run.step` jobs (ONE_RUN_ENGINE.md §4.2 item 3), so API replicas stay HTTP-only. Its in-memory dirty set loses wakes on a crash until the 60 s sweep; BOSSAPP-1539's durable flag closes that.

Already safe and kept: backup scheduler lease (S/backup_scheduler.py:134), extension job leases (engine/boss_engine/extensions/jobs.py:3-14), ticket sync, Slack socket mode, intake and chat-outbox competing consumers (S/event_intake.py:1215; S/chat_reply.py:716), telemetry retention advisory lock (S/telemetry_retention.py:1169), identity maintenance (ID/maintenance.py:136), capacity steward lock (S/capacity_steward.py:239), workflow schedules (S/workflow_schedules.py:916-933), monitor rule groups, bots, improve. The API's thread list lives in S/system_threads.py:31.

### 2.2 Limits and guards held in one process

| Assumption | Where | Breaks | Fix |
|---|---|---|---|
| `run_liveness.run_once` joins a duplicate delivery only through an in-process dict | S/run_liveness.py:66-110; S/code_task_service.py:3634 | A redelivery on another replica starts a second pipeline; fencing stops its writes, but processes and model spend are doubled | Take the run fence (`run_fencing.claim_run`) **before** executing; a second claimant exits |
| Host admission samples the **serving API container's** /proc, cgroup and disk at claim for heavy jobs. **Light agent jobs already admit against the polling worker's own reported memory** (#392, commit 6fc851a06). | S/admission.py:138 (`sample`), :645-690 | Heavy jobs: measures the wrong host | Extend #392's "worker reports its own memory on every poll" to every resource and every job class, published into `nodes.capacity` (§3.4) |
| Capacity steward uses the same local capacity | S/capacity_steward.py:233-239 | Wrong host | Same |
| ~~Model limiter is a process singleton~~ **Fixed in #392 (BOSSAPP-1512):** S/model_call_slots.py counts model calls install-wide in Postgres: FIFO per provider lane, a shared AIMD cap and backoff, transaction-scoped advisory locks only | S/model_call_slots.py:1-30 | no | Done; keep |
| `InMemoryRateLimiter` for high-cost endpoints ("not shared across replicas") | API:1093-1136, :1190 | N times the rate | Postgres buckets (`identity_rate_limits`, as login already uses, ID/ratelimit.py:69) |
| Intake token buckets in memory | S/event_intake.py:903-925 | N times the rate | Postgres buckets |
| Webhook 60/min: count then insert | S/workflow_webhooks.py:83, :564-575 | Small overshoot | Advisory lock per trigger |
| Caches with TTL only: grants 15 min, engine policy 60 s, connector catalogue, hardware policy, ontology packs, fleet host tokens | ID/grants.py:312; ID/legacy.py:200; S/engine_policy.py:85; S/connector_catalog.py:292; S/hardware_providers.py:107; S/knowledge/ontology_packs.py:174; S/fleet.py:184 | A change on replica A is stale on B for up to 15 min (a revoked grant still works) | One `boss_cache_invalidate` NOTIFY, as the identity epoch already does (ID/epoch.py:50-62) |

Already safe: heavy slot state is in the database (S/heavy_slot.py:39-44); identity policy cache keyed by epoch with NOTIFY; link rules dropped on NOTIFY; settings are env-only.

### 2.3 Local disk, processes and ports

| Assumption | Where | Breaks | Fix |
|---|---|---|---|
| **Builds run inside the API request** for up to 2 hours (`/v1/code-tasks/step`, API:8509, 7,200 s read timeout W/control_plane.py:76) because the CLI binaries live in the API image | S/code_task_service.py:3598 | The build lives on whichever replica the load balancer picked; LB idle timeouts cut it | Builds run on executors (§3.1) |
| `serve.py` binds the preview origin only with one uvicorn worker ("one listener in one process is the whole design") | apps/api/serve.py:108-118; apps/api/app/preview_origin.py:33, :370 | The preview proxy forwards to local ports | Preview origin routes by the preview's node (§3.6) |
| Live activity reads CLI transcripts from the local `~/.claude/projects` | S/live_activity.py:25; route API:8717 | Must hit the node running the build | Transcript as a stream in Postgres (`run_stream_chunks`, ONE_RUN_ENGINE.md §3.12) |
| Workspaces, sandboxes, temp dirs and the reaper's "lease held in this container" check | S/resource_reaper.py:163-210; S/deploy_service.py:629; `BOSS_SANDBOX_ROOT_PATH` config.py:657 | Assume build and API share a filesystem | Node-local to the executor that owns the run |
| Docker-mode previews, `reap_docker`, process-group signals use the local daemon and pids | S/preview_service.py:3917-4065; S/resource_reaper.py:444 | Same-host only | Node-affine ownership; the Docker socket stays unmounted (S/host_jobs.py:3) |
| CLI device sign-in holds the subprocess in memory | S/subscription_sign_in.py:349 | Next request may hit another replica | Run on an executor; route the sign-in session to its node |
| Vault master key file created with `O_EXCL` on first boot | ID/vault.py:222-270; `BOSS_MASTER_KEY_FILE` config.py:624 | Two first boots make two keys | Pre-provision as a secret; `BOSS_MASTER_KEY_AUTOCREATE=0` in the HA profile |
| Volumes shared by `api` and `worker` on one host: artifacts, identity, backups, repos, sandboxes, CLI homes, toolchain cache | C:758-797, :1083-1106 | Not shareable across hosts as-is | Artifacts and backups to an S3-compatible store (settings exist, config.py:79-83); identity as a secret; the rest node-local |
| Pending GitHub token revocations in memory | ID/github_setup.py:702 | Lost on replica death | Database row |

### 2.4 Things already fine for HA

Sessions, WebAuthn/MFA/SAML/OIDC challenges and rate limits in Postgres; CSRF and OAuth state are HMAC-sealed (ID/sessions.py:80; ID/github_app.py:570), so every replica needs the same keys, which come from the identity secret; LISTEN/NOTIFY listeners per process (S/event_stream.py:323, S/worker_longpoll.py:38, ID/change_feed.py:103) work across replicas; drain on SIGTERM is per process and hands jobs back (S/drain.py:69-125); the chat-turn boot sweep is already host-scoped (S/chat_turns.py:362-377). Redis is not required today: only the optional agent bus uses it (S/agent_bus.py:67-88).

---

## 3. Design

### 3.1 Three roles, one image family

| Role | Process | Scales on | State |
|---|---|---|---|
| `api` | uvicorn serving HTTP, SSE and MCP; listeners for NOTIFY | CPU / requests | none local |
| `executor` | the worker loop **plus** the build runtime (today's API image already carries the CLIs; the executor runs that image with `BOSS_ROLE=executor`) | queue depth | node-local workspaces, sandboxes, previews, CLI homes |
| `scheduler` | not a separate deployment: whichever `api` or `executor` holds a tick family's lease runs it | n/a | none |

On the single-host install all three roles stay in today's two containers, so nothing changes for laptops.

Moving builds into the executor is the same change as BOSSAPP-1515 (builds as recorded steps run by the worker). Until that lands, the HA profile routes `POST /v1/code-tasks/step` to the executor's own local API endpoint, so a build never crosses the load balancer.

### 3.2 Node registry

New table `nodes (id, role, version, host, started_at, heartbeat_at, capacity JSONB, draining)`. Each process upserts its row every 10 s; a node is dead when its heartbeat is older than 45 s. The worker's existing registration (W/main.py:594 → `/v1/workers/register`, API:24572) is folded in.

Everything that owns a local resource records `node_id`: `owned_resources` (already has `node`), `app_previews`, `deployment_runs` (while still threaded), discovery runs, sandboxes, sign-in sessions. **Rule: a process may only reap, fail or signal what belongs to its own node, or to a node that is dead.** A generated test checks every boot sweep and reaper against that rule.

### 3.3 Scheduler leases

`scheduler_leases (family, holder_node, fence, expires_at)`, the same shape as `extension_job_leases`. Each tick family (delivery workflows safety sweep, Shepherd, health, monitoring, servers, ambient, bots, wakeups, process manager, factory flow, focused agents, metatron, storage watch, skill sync, system doctor's install checks, CLI login refresh) takes its lease with a 30 s TTL and renews while running. A holder that dies loses it within 30 s. With the run engine's event-driven advance (ONE_RUN_ENGINE.md §4) most ticks become safety sweeps, so a 30 s gap on failover costs nothing on the hot path.

A committed registry, `S/background_work.py`, declares every background loop as `per_process` (harmless to run everywhere: memory trim, stall watch), `per_node` (its own local resources) or `singleton` (leased). A test fails on any loop in S/system_threads.py or W/main.py that is not declared.

### 3.4 Admission and capacity per node

Each executor samples its own host (the code in S/admission.py:138 moves into the executor) and publishes it into `nodes.capacity`. Claims come from executors, so `claim_job` admits a heavy job against the **claiming** node's row, under the existing `boss.admission` advisory lock. The capacity steward plans per node. The heavy slot stays as it is (database state).

### 3.5 Shared limits

- Model concurrency: **done** (S/model_call_slots.py, #392). It is already install-wide and pooler-safe; nothing to add for HA.
- HTTP and intake rate limits: the Postgres bucket the identity layer uses.
- Cache invalidation: `NOTIFY boss_cache_invalidate '<cache>:<key>'`; every TTL cache listed in §2.2 subscribes. TTLs stay as a backstop.

### 3.6 Previews and transcripts across nodes

- A preview runs on the executor that built it. `app_previews.node_id` and an internal address are recorded. The preview origin (any API replica) proxies to that node's internal preview port, including the WebSocket upgrade. If the node dies, the preview is marked `lost` and the run engine restarts it on another node when the step asks.
- The live transcript and step logs become run streams in Postgres (ONE_RUN_ENGINE.md §3.12), so any API replica can serve them and the console needs no sticky routing.

### 3.7 Postgres and Redis

- **External Postgres** (managed, or Patroni / CloudNativePG) with synchronous replication for the HA profile. The app reconnects with `pool_pre_ping`; listeners reconnect and the 5 s sweep backstops (S/worker_longpoll.py) cover NOTIFYs lost during a failover.
- **Connection pooling.** LISTEN needs session connections, so listeners always connect directly. **PgBouncer in transaction mode is not supported today**, because the code relies on session state in two places:
  - **session advisory locks** (`pg_advisory_lock`, held across transactions) in six files: S/governed_code_task_service.py:2033 (the auto-retry cap), S/stack_deploy.py, S/telemetry_retention.py, S/ambient/owners.py, S/knowledge/repo_index.py and S/golden_journeys/service.py;
  - **connect-time `SET statement_timeout` and `idle_in_transaction_session_timeout`** (engine/boss_engine/db.py:350-354), which transaction pooling would apply to whichever client next gets that server connection.

  PgBouncer in **session** mode works. Transaction mode becomes possible only after the session locks become transaction-scoped locks or lease rows, and the connect-time settings become `SET LOCAL` per transaction. That is listed as an optional step (§6), not assumed.
- **Redis: optional.** Used for the agent bus and, when present, the model-limiter semaphore. BOSS stays Postgres-only by default.
- Connection budget: per replica `pool_size` (engine/boss_engine/db.py:323) plus listeners; the chart computes `max_connections` needs from replica counts.

### 3.8 Failover behaviour

| Failure | What happens | Time to recover (HA profile) |
|---|---|---|
| API replica dies | LB health check removes it; SSE clients reconnect with Last-Event-ID to another replica (replay from DB) | under 10 s |
| Executor dies mid-build | Job lease expires (HA profile: TTL 60 s, heartbeat 15 s, from today's 300/60, W/config.py:33). Another executor reclaims it with a new `fence_epoch`. It restores the workspace from the last stage checkpoint (§3.10) and **redoes the stage that was in flight**. The dead node's processes are gone with it, and its rows are released by the dead-node rule. | detection about 75 s, **plus** workspace restore (seconds to a minute), **plus** redoing the in-flight stage (minutes; up to the stage's budget, for example 25 min for implement). After BOSSAPP-1515 the redo shrinks to the in-flight step. |
| Scheduler holder dies | Lease expires; another node takes the family | under 30 s |
| Postgres primary fails over | Connections drop and reconnect; in-flight transactions retry where they are idempotent; listeners resubscribe | per Postgres (typically under 30 s) |
| Rolling upgrade | Old executors drain (S/drain.py) and hand back jobs; new-version executors claim only runs pinned to their version (§4.2) | no loss |

### 3.9 How governance is preserved

| Control | In HA |
|---|---|
| Approvals and decisions | Database transitions (S/decisions.py:512); any replica serves them |
| Budgets | Reservations are database rows; the failover test asserts no double reservation or double spend under concurrent claims |
| Identity | Sessions, challenges and rate limits in Postgres; signing and CSRF keys from the shared identity secret; the identity epoch NOTIFY invalidates policy caches on every replica |
| Sandbox and egress | Per executor node: each node runs its sandbox runtime and egress proxy; the per-run allowlist is a database row (S/run_egress.py:50) |
| Heavy slot and admission | Database state, admitted per node (§3.4) |
| Review gates | Unchanged; gate steps are database state |
| Audit | Hash chain writes take an advisory lock per org (ID/audit.py:476), which is cross-process; every node writes into the same chain |
| Memory admission | Per node, from that node's own capacity |


### 3.10 Work in progress lives on the node that dies

A build's workspace (checkout, edits, test caches) is node-local (§2.3), so a reclaimed build on another executor starts with nothing. **Completed stages must therefore be checkpointed off the node:**

- At the end of every stage that changed files, the executor commits the workspace to a BOSS-owned ref, `refs/boss/checkpoints/<run_id>/<stage>`, and pushes it through the egress fence to the run's repo. That uses the same fenced GitHub access the build already has. Where pushing is not allowed, it uploads a `git bundle` to the object store instead. The checkpoint's sha is recorded on the stage's result.
- On reclaim, the new executor fetches the last checkpoint, re-creates the sandbox and continues from the next stage. Untracked caches (dependencies, toolchains) are rebuilt or come from the shared toolchain cache.
- Checkpoint refs are deleted when the run ends. A reaper removes refs of runs that ended without cleanup.
- Recovery time is honest: detection, plus restore, plus **redoing the in-flight stage**. The release notes report all three, measured by the failover gate.

### 3.11 Split brain: a node that thinks it is alive but is not

Database fencing (`fence_epoch`, owner-token writes) stops a stale owner's **database** writes. It does not stop a `git push`, a PR comment, a preview start or a deploy apply from a node that lost its lease but is still running, for example after a network partition from Postgres. So:

- **Self-fencing.** An executor that has failed to renew its leases for 30 s stops all its work: it SIGTERMs its process trees, refuses new side effects and exits. 30 s is below both the 45 s dead-node threshold and the 60 s job TTL. Other nodes therefore never act on its work while it might still be acting, because it stops first.
- **Fence check before every external side effect.** The narrow set of irreversible actions (push, PR open or merge, deploy apply, preview start, a provider-billed model call) re-reads the job's `fence_epoch` right before acting and aborts if it has moved. Pushes to branches use `--force-with-lease` against the sha the step expects.
- **Scheduler tick writes carry the lease fence** in their `WHERE` clause (`... AND (SELECT fence FROM scheduler_leases WHERE family = :f) = :my_fence`), so a tick from a holder that lost its lease commits nothing.
- The failover gate includes a partition case: Postgres is blocked for one executor while the executor keeps running. It must stop within 30 s, and no push or PR from it may land after the reclaim.


### 3.12 Settings: a deployment profile

Everything here is Community. FEATURES.md:187 still lists HA as "planned Enterprise" and is corrected when the profile ships.

| Setting | Default | `single` | `ha` | `ha` requires |
|---|---|---|---|---|
| `BOSS_DEPLOYMENT_PROFILE` | `single` | today's two containers on one host | API and executor roles on two or more nodes | a managed Postgres (`DATABASE_URL` external); two or more nodes; an S3-compatible bucket for artifacts and backups; the master key and run-data keys from a provider every node can reach (a mounted secret, Vault Transit or a cloud KMS; not the per-host file keyring); unique node ids. Startup refuses `ha` and names whatever is missing. |

What `ha` turns on: lease TTL 60 s and heartbeat 15 s (from 300/60); self-fencing (§3.11); `BOSS_MASTER_KEY_AUTOCREATE=0`; schema applied only by the migrate job; preview-origin routing by node; transcripts only as run streams; the advancer's heavy steps on executors.

Always on, in both profiles: the node registry and the dead-node rule, scheduler leases, the run fence before execute, Postgres-backed limits and cache invalidation. They cost nothing on one host and remove the single-instance bugs there too.
---

## 4. Helm chart

### 4.1 Contents (`deploy/helm/boss`)

- `api` Deployment (2+ replicas), HPA on CPU, PodDisruptionBudget `minAvailable: 1`, readiness on `/health` (API:4327).
- `executor` StatefulSet per version (`executor-<version>`), each pod with its own PVC for workspaces, sandboxes and CLI homes; KEDA `ScaledObject` with the Postgres scaler on queue depth.
- `web` Deployment (console).
- `egress` and `sandbox-service` per executor (sidecar or DaemonSet, depending on microVM support of the cluster).
- `migrate` Job as a `pre-install`/`pre-upgrade` hook, running schema application as the owner role under an advisory lock; app pods start only after it succeeds.
- Secrets: master key, identity keys, database URLs (owner and app roles), provider keys by reference.
- External Postgres required; optional Redis; optional S3-compatible bucket for artifacts and backups.
- NetworkPolicies: only `api` is reachable from ingress; executors reach Postgres, the egress proxy and the API.
- Values for three sizes (small, medium, large) with documented CPU, memory, disk and connection counts.

### 4.2 Autoscaling and per-version pools

KEDA query for one pool:

```sql
SELECT count(*) FROM jobs j JOIN workflow_runs r ON r.id = j.payload->>'run_id'
 WHERE j.status IN ('queued','failed_retryable') AND j.run_after <= now()
   AND j.workload_class = 'heavy' AND r.code_version = :version
```

This query is a sketch. The real one counts two things for the version:
- **heavy jobs whose code task or run is pinned to the version**: `code_task_runs` queued or running joined through the job's `code_task_run_id`, plus `workflow_runs.code_version`;
- **heavy jobs that have no run at all** (for example KG index or docs jobs). `jobs` gains `code_version`, stamped at enqueue, so these can be counted too.

The join shape becomes final once the run engine stamps `code_version` (ONE_RUN_ENGINE.md §3.10). Until then the pool for the current version takes all jobs.

**Schema rules for two versions on one database (expand, then contract).** Two executor pools of different versions share one schema. So:
- release N's migrations only **expand**: add tables, nullable columns, indexes and new enum words. Old code keeps working against them;
- readers tolerate columns and statuses they do not know;
- **contracting** (drop, rename, `NOT NULL` on an existing column, removing a status word) waits until no pool older than N is running.

The house style is already additive (`CREATE TABLE IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`). A test diffs the schema between releases and fails on a contraction that is not marked for a release at least two versions later. On upgrade the chart adds `executor-<new>` and keeps `executor-<old>` running until no unfinished run is pinned to `<old>`, then scales it to zero and a cleanup Job removes it. This is the same shape as Vercel's Postgres World chart (a worker Deployment per version, scaled to zero by KEDA).

Executors scale down only through drain: KEDA's cooldown triggers SIGTERM, drain hands back jobs, the pod exits.

### 4.3 What the chart does not support at first

Docker-mode previews (no Docker socket in Kubernetes; process and microVM previews only), the laptop's local supervisor, and multi-region.

### 4.4 Builds that need Docker on Kubernetes

Some builds need a Docker daemon: compose-based tests, image builds, deploy rehearsals. On the single host they get it through the host helper (S/host_jobs.py), never through a mounted socket. On Kubernetes there are three options. **Decision (operator, 2026-11-29): the first, with the second as the fallback.**
1. **MicroVM sandboxes** (sandbox-service) on nodes with KVM: each build gets its own VM with its own Docker. Strong isolation and no privileged pods. It needs KVM-capable node pools.
2. **An enrolled build host**: a VM outside the cluster, enrolled as an agent host. Docker-needing stages are routed there by the run plane (S/run_plane.py).
3. **Privileged Docker-in-Docker or a rootless BuildKit sidecar** per executor: easiest, but a privileged pod weakens the sandbox. **Not in v1**: the operator chose microVMs with an enrolled build host as the fallback.

The executor advertises whether it can run Docker. Stages that need it are admitted only on a node that can, and are otherwise held with a reason.

---

## 5. Alternatives considered

| Option | Why not |
|---|---|
| **Active-passive (one live host, a warm standby)** | Simple and catches host failure, but no scale-out, a long switchover, and every single-instance assumption stays. A reasonable interim for small customers; the HA profile supersedes it. |
| **Make every API replica also an executor in one process (symmetric nodes)** | Fewer processes, but builds would still bind to whichever replica the LB picked, and HTTP latency suffers under build load. The minimum topology does co-locate the two roles on each of two nodes, **as separate processes**, so they can be split onto more nodes later without a redesign. |
| **Leader election for everything (one leader runs all background work)** | One lease is easier, but one slow tick then delays all the others, and failover of the whole family at once is a larger blast. Leases per tick family cost the same table. |
| **Require Redis for locks, limits and streams** | Adds a required service on laptops and a second source of truth; Postgres already has what we need. Redis stays an optional backend. |
| **A shared RWX volume for workspaces** | NFS-class volumes are slow for git and builds and fail in surprising ways under concurrent writers; node-local disk plus node affinity is simpler and faster. |

---

## 6. Migration plan, in small shippable steps

Each step is useful on a single host too and changes nothing for laptops.

1. **Unique ids and token fences.** Worker id from host or pod name; workflow step heartbeat gets a lease token (S/workflows.py:6319).
2. **Node registry** and the dead-node rule for the reaper, boot sweeps for deploys, discoveries and previews, and `app_previews.node_id`.
3. **`background_work.py` registry** with the generated test; scheduler leases for every `singleton` loop; agent wakeups claimed with `SKIP LOCKED`.
4. **Run fence before execute** in `run_once`.
5. **Shared limits:** model slots, HTTP and intake buckets in Postgres; `boss_cache_invalidate`.
6. **Migrations as a locked job**; `BOSS_MASTER_KEY_AUTOCREATE=0` for the HA profile.
7. **Executor role:** builds run on the claiming node (ties to BOSSAPP-1515); admission per node.
8. **Preview origin routes by node**; transcripts as run streams (BOSSAPP-1510).
9. **Compose HA profile** for two hosts (two API, two executors, external Postgres), used by the failover test.
10. **Helm chart** with KEDA, per-version pools (after BOSSAPP-1518 stamps `code_version`), sizing docs.
11. **Stage checkpoints and self-fencing** (§3.10, §3.11): checkpoint refs per stage, the lease-loss stop, and fence checks before external effects.
12. **Failover test in the release gate** for the HA profile.
13. *(Optional)* **Transaction-pooling readiness**: session advisory locks become transaction locks or lease rows, and connect-time settings become `SET LOCAL`. Then PgBouncer transaction mode is supported.

---

## 7. Test strategy

- **Static, generated, every change:**
  - every background loop is declared in `background_work.py` (§3.3);
  - every boot sweep and reaper filters to own or dead nodes;
  - every in-process cache is either keyed by epoch or subscribed to `boss_cache_invalidate`;
  - no module-level lock or counter guards a cross-process invariant (lint over `threading.Lock` and module-level dicts in S/, with an allowlist).
- **Two-process tests on one machine** (cheap, in the normal suites): two API processes and two worker processes on the test database; assert one wakeup turn per wakeup, one run of each singleton tick per interval, no double model slot, a cache change visible on the other process within 1 s, a second delivery of a build exits without starting a pipeline.
- **The HA failover gate** (`scripts/ha-failover-gate.sh`, a new tier in scripts/e2e-gate.sh, built on scripts/soak_concurrent_builds.sh). It **runs on boss-1, not the laptop** (operator decision): two nodes as VMs or containers on boss-1, plus a Postgres standing in for the managed one. On the compose HA profile with the scripted engine (no model spend), start six builds and a workflow with a waiting hook, then in turn:
  1. kill one API replica mid-build: the console stream reconnects with no lost event; all builds finish;
  2. kill one executor mid-build: its builds are reclaimed by the other executor within 90 s and restored from their last stage checkpoint. Only the in-flight stage is redone, and no completed stage (step) is repeated. The gate reports detection, restore and redo time separately;
  2b. partition one executor from Postgres while it keeps running: it self-fences within 30 s, and none of its pushes or PRs land after the reclaim;
  3. kill the scheduler holder: a singleton tick resumes within 30 s, with no tick run twice;
  4. restart Postgres (primary failover where the profile has a replica): everything reconnects and finishes.

  Pass criteria: every run completes, `llm_calls` and budget reservations match the scripted engine's expected counts exactly (no doubled spend), no orphaned `owned_resources`, the safety-sweep counter is zero. Recovery times go in the release notes.
- **Chart test:** `helm install` on a stock kind cluster with the small values, then the plumbing tier of the e2e gate against it.
- **Memory:** scripts/memory-budget.sh per role; the executor's budget is what a build needs, the API's must shrink once builds leave it.

---

## 8. Risks

| Risk | Mitigation |
|---|---|
| The executor split moves the heaviest code path (builds) | It is the same move as BOSSAPP-1515; interim routing to the executor's local API keeps the code unchanged at first. |
| Shorter lease TTLs reclaim a slow but healthy build | Heartbeat every 15 s, TTL 60 s only in the HA profile; reclaim is fenced, so a late heartbeat from the old owner cannot write. |
| Split brain: a partitioned node keeps pushing | Self-fencing at 30 s without renewal, fence re-check before every external effect, `--force-with-lease` (§3.11). |
| A reclaimed build has lost its workspace | Stage checkpoints to a BOSS ref or object store (§3.10). |
| Postgres becomes the single point of failure | That is the explicit trade: external HA Postgres is required for the HA profile and documented. |
| More connections (listeners per replica) | Connection budget in the chart; listeners share one connection per process per channel group. |
| Two-host compose profile drifts from the chart | The failover gate runs on the compose profile; the chart runs the plumbing tier; both use the same images and env. |
| Laptop regressions | Every step keeps the single-host layout and is tested on it first. |

---

## 9. Operator decisions (2026-11-29)

1. **Edition:** everything is Community. HA is the `ha` deployment profile (§3.12), not a paid tier.
2. **Minimum topology:** two nodes plus a managed Postgres. Each node runs one API and one executor process.
3. **Recovery target:** about 75 s to resume a build after an executor dies, **plus redoing the in-flight stage**, is acceptable.
4. **Redis:** optional, never required (recommendation accepted).
5. **Previews on Kubernetes:** process and microVM previews only; no Docker-mode previews on the chart (recommendation accepted).
6. **Multi-region:** out of scope (recommendation accepted).
7. **Failover gate:** runs on boss-1, not the laptop.
8. **PgBouncer:** transaction mode is not supported in v1. Session mode or direct connections only; optional step 13 stays a later option.
9. **Docker-needing builds on Kubernetes:** microVMs, with an enrolled build host as the fallback. Privileged Docker-in-Docker is not part of v1.
10. **Sweep floor:** the workflow advancer's 20 s recheck of seen-only waits stays until every wait is a hook (ONE_RUN_ENGINE.md §4.2).
