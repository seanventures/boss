# BOSS Official Kubernetes Helm Chart (`v1.5.5`)

**Ticket:** `BOSSAPP-1524` (High-Availability Control Plane & Kubernetes Chart)  
**Related:** `BOSSAPP-1518` (Run Code-Version Pinning)

Deploys the **BOSS (Business Operating System Sentinel)** control plane in stateless, multi-replica High-Availability mode on Kubernetes (`>= 1.26`) with external managed PostgreSQL, optional external Redis, per-version pinned worker pools, PodDisruptionBudgets, NetworkPolicies, and budget-governor-enforced autoscaling.

---

## Architecture & Core Invariants

1. **Stateless Multi-Replica API (`api-deployment.yaml`)**: Serves HTTP, SSE, and MCP behind a Kubernetes `Service`/`Ingress` with `maxUnavailable: 0` rolling updates, `readinessProbe`/`livenessProbe` on `/health`, non-root `securityContext`, and pod anti-affinity.
2. **Lease-Fenced Singleton Coordination (`LeaderElector`)**: Periodic control-plane loops (`schedule_ticks`, `retention_sweeps`, `backup_scheduler`, etc.) coordinate through PostgreSQL advisory locks + monotonic fencing tokens (`ha_scheduler_leases`) so multiple replicas never double-execute singleton work.
3. **Stateless Worker & Per-Version Pinned Pools (`worker-deployment.yaml`, `worker-version-pool.yaml`)**: Workers derive unique `BOSS_WORKER_ID` values from Kubernetes pod names (`metadata.name`), renew job leases with heartbeat + 30s self-fencing, drain gracefully over `terminationGracePeriodSeconds: 120`, and support per-version pinned pools (`BOSSAPP-1518`) so in-flight runs complete on the code version they started on.
4. **Budget Governor Always Wins (`hpa-keda.yaml`)**: Both the BOSS engine autoscaler (`compute_worker_scaling_decision`) and the KEDA `ScaledObject` PostgreSQL query clamp desired worker replicas to `0` whenever org/project budget enters `red`/`exhausted`, and cap scaling at `autoscaling.budgetGovernor.concurrencyCeiling` regardless of queue depth.

---

## Prerequisites

- Kubernetes `>= 1.26` (stock `kind`, EKS, GKE, AKS, or bare-metal K8s)
- Helm `>= 3.12`
- External managed PostgreSQL 16+ (RDS, Cloud SQL, Azure Flexible Server, or CloudNativePG)
- *(Optional)* External managed Redis 7+ with TLS for HA pubsub & agent bus (BOSS runs Postgres-only with `LISTEN/NOTIFY` by default)
- *(Optional)* KEDA `>= 2.12` installed in the cluster when `autoscaling.keda.enabled=true`
- S3-compatible object storage bucket for artifacts and backups

> **Important (PgBouncer):** PgBouncer **transaction pooling is not supported in v1** because `LISTEN/NOTIFY` and connect-time session timeouts require session state (`docs/design/HA_CONTROL_PLANE.md §3.7`). Use direct PostgreSQL connections or PgBouncer **session** mode only.

---

## 1. Pre-Provision Required Kubernetes Secrets

Never hardcode credentials in `values.yaml`. Create the required secrets before running `helm install`:

```bash
kubectl create namespace boss

# 1. External PostgreSQL connection string
kubectl -n boss create secret generic boss-postgres-credentials \
  --from-literal=database-url='postgresql+psycopg://boss_app:<PASSWORD>@boss-pg-ha.db.internal:5432/boss?sslmode=verify-full'

# 2. Shared master key (32 random bytes, base64-encoded; BOSS_MASTER_KEY_AUTOCREATE=0 in HA)
openssl rand -base64 32 > /tmp/master.key
kubectl -n boss create secret generic boss-master-key \
  --from-file=master.key=/tmp/master.key
rm -f /tmp/master.key

# 3. Optional: External Redis connection string (required when externalRedis.enabled=true)
kubectl -n boss create secret generic boss-redis-credentials \
  --from-literal=redis-url='rediss://:<PASSWORD>@boss-redis-ha.cache.internal:6379/0'
```

---

## 2. Install on a Stock Cluster

> **Upgrade note: API authentication is now ON for Helm installs.** The chart now sets
> `BOSS_REQUIRE_API_AUTH=true` (`api.requireApiAuth: true`). Earlier charts left it unset and the
> code default was off, so every `/v1` request was let through the transport check. After this
> upgrade every `/v1` request needs a signed-in session, an API key or a run token:
>
> - **Workers** are covered: they authenticate with short-lived vault-minted credentials
>   (`worker.ephemeralCredentials: true`, the master key mounted from `secrets.existingMasterKeySecret`).
> - **This chart deploys no console.** A console, script or CI job you run yourself against the API
>   needs a key: create a service account key in the console and send `Authorization: Bearer <key>`.
> - `api.requireApiAuth: false` is a dev/test opt-out only; the API logs a warning at startup.
>
> **MCP servers on private addresses** are refused unless allowed (security audit C-03). Servers
> registered before this release were allowed once on upgrade (API log: `[upgrade] … allowlisted`);
> add new ones with "Allow this private address" in Skills & MCP, the MCP URL allowlist, or
> `BOSS_OUTBOUND_ALLOW_PRIVATE` via `api.extraEnv` / `worker.extraEnv`.

### Build sandbox (gVisor, required)

Builds run in the api and worker pods with the same boundary as Compose
([docs/community/SANDBOX.md](../../../docs/community/SANDBOX.md)): each build runs as its own
unprivileged uid with its network fenced, and the chart sets `BOSS_SANDBOX_ISOLATION=required`,
so a build the pod cannot sandbox is **refused** ("Sandbox unavailable"), never run as the control
plane's uid. On top of that the pods run under gVisor (`sandbox.runtimeClassName`, default
`gvisor`: GKE Sandbox, or install gVisor and a `RuntimeClass` with handler `runsc`).

Like Compose (`user: 0:0`, `cap_add: NET_ADMIN`), those pods start as root only to install the
fence, then the entrypoint becomes `boss` for good. `sandbox.podSecurityContext` and
`sandbox.containerSecurityContext` replace the api/worker security contexts while the sandbox is on.

The render fails rather than deploy a weaker boundary silently:

| Setting | Result |
|---|---|
| defaults | gVisor pods + per-run uid sandbox, builds refused when unavailable |
| `sandbox.runtimeClassName=""` | fails unless `sandbox.allowSharedKernel=true` (per-run uid sandbox on the default runtime, the Compose boundary) |
| `sandbox.network=off` | fails; the network fence is only switched off with the sandbox |
| `sandbox.enabled=false` | fails unless `sandbox.allowUnsandboxedBuilds=true` (`BOSS_SANDBOX_ISOLATION=off`; never with untrusted code) |
| `BOSS_SANDBOX_*` in `api.extraEnv` / `worker.extraEnv` | fails; set it through `sandbox` |

### Stock / Small Cluster Defaults (`values.yaml`)

```bash
helm upgrade --install boss ./deploy/helm/boss \
  --namespace boss --create-namespace \
  --set externalPostgres.host=postgres.db.internal \
  --set objectStorage.bucket=my-boss-artifacts
```

### Production Multi-Replica HA Profile (`values-ha.yaml`)

```bash
helm upgrade --install boss ./deploy/helm/boss \
  --namespace boss --create-namespace \
  -f ./deploy/helm/boss/values-ha.yaml \
  --set externalPostgres.host=boss-pg-ha.db.internal \
  --set externalRedis.host=boss-redis-ha.cache.internal \
  --set ingress.hosts[0].host=boss.example.com
```

Verify rollout:

```bash
kubectl -n boss rollout status deployment/boss-api
kubectl -n boss rollout status deployment/boss-worker
kubectl -n boss get pods,pdb,hpa,netpol
```

---

## 3. Sizing Profiles

| Profile | API Replicas | Worker Replicas | API Requests / Limits | Worker Requests / Limits | Postgres `max_connections` | Recommended Workload |
|---|---:|---:|---|---|---:|---|
| **small** | 2 | 2 | `250m / 512Mi` → `1 / 1Gi` | `500m / 1Gi` → `2 / 4Gi` | 80 | Dev/staging clusters, up to 10 concurrent runs |
| **medium** | 3 | 4 | `500m / 1Gi` → `2 / 2Gi` | `1 / 2Gi` → `4 / 8Gi` | 200 | Production team HA, up to 40 concurrent runs |
| **enterprise** | 5 | 8 (autoscale up to 24) | `1 / 2Gi` → `4 / 4Gi` | `2 / 4Gi` → `8 / 16Gi` | 450 | Multi-org enterprise HA with KEDA & version pools |

### Database connections (BOSSAPP-1644)

Every API process holds, at its busiest, its request pool (`externalPostgres.poolSize` +
`maxOverflow`), the workflow advancer's own pool (4 pass threads + 8 fast + 4 slow lanes + 4), the
model call slots' pool (4) and ~4 LISTEN / leader connections: **48 at 10 / 10**. Each API pod
has ONE budget, `api.dbConnections` (empty: 48 for one process, 96 when `api.workers` runs
several), and divides it among its worker processes; it starts no more processes than fit at the
floors (23 each). At start the API compares the whole install with `max_connections` and says
when it does not fit.

Keep, per profile:

```
api.replicaCount × api.dbConnections
  + worker replicas × (poolSize + maxOverflow)
  + ~25 (backups, the console's server, an operator's psql, Postgres's reserved slots)
  ≤ Postgres max_connections
```

With the chart's defaults (poolSize 10, maxOverflow 10: 48 per API pod with one process, 20 per
worker pod):

| Profile | API pods × 48 | Worker pods × 20 | + 25 | Needs `max_connections` | Profile sets | Fits? |
|---|---:|---:|---:|---:|---:|---|
| small | 96 | 40 | 25 | **161** | 80 | No: raise it to ≥ 170, or lower poolSize / maxOverflow (an API process holds 32 at 2 / 2) |
| medium | 144 | 80 | 25 | **249** | 200 | No: raise it to ≥ 250, or poolSize / maxOverflow 6 / 6 (an API process holds 40; 120 + 48 + 25 = 193) |
| enterprise | 240 | 160 | 25 | **425** | 450 | Yes |

`api.dbConnections` divides a pod's budget among SEVERAL API processes (`api.workers`); one
process always holds what its pool settings say.

With PgBouncer (`externalPostgres.pgbouncerPoolMode: transaction`) the server-side count is the
bouncer's pool, and these are client connections to it.

---

## 4. Zero-Downtime Rolling Upgrade Runbook (with `BOSSAPP-1518` Code Pinning)

BOSS follows **expand-then-contract** schema migrations so two BOSS versions can safely share one database during upgrades:

1. **Keep the previous version pool draining while adding the new version pool (`1.5.5`)**:
   ```yaml
   workerVersionPools:
     - version: "1.5.5"
       imageTag: "1.5.5"
       replicaCount: 2
       minReplicas: 1
       maxReplicas: 16
       draining: false
     - version: "<previous release>"
       imageTag: "<previous release>"
       replicaCount: 1
       minReplicas: 0
       maxReplicas: 4
       draining: true
   ```
2. **Apply the Helm upgrade**:
   ```bash
   helm upgrade boss ./deploy/helm/boss -n boss -f ./deploy/helm/boss/values-ha.yaml -f upgrade-pools.yaml
   ```
   - API rolls out with `maxUnavailable: 0` and readiness probes on `/health` (zero HTTP downtime; SSE clients reconnect via `Last-Event-ID`).
   - New runs start on `1.5.5` workers; in-flight runs of the previous release finish on its `boss-worker-v<previous>` pool with zero code-version hold interruptions.
3. **Retire the drained pool**: Once `GET /v1/workflow-code/receipt` reports zero active runs pinned to the previous release and KEDA scales its pool to `0`, remove that entry from `workerVersionPools` and re-run `helm upgrade`.

---

## 5. Failover & Chaos Verification Runbook

Validate HA invariants after install or upgrade:

1. **Kill an API replica mid-request**:
   ```bash
   kubectl -n boss delete pod -l app.kubernetes.io/component=api --grace-period=0 --force $(kubectl -n boss get pod -l app.kubernetes.io/component=api -o jsonpath='{.items[0].metadata.name}')
   ```
   - Remaining API replicas keep serving; PDB preserves `minAvailable`; SSE streams replay cleanly from Postgres.
2. **Kill an active worker replica mid-build**:
   ```bash
   kubectl -n boss delete pod -l app.kubernetes.io/component=worker --grace-period=0 --force $(kubectl -n boss get pod -l app.kubernetes.io/component=worker -o jsonpath='{.items[0].metadata.name}')
   ```
   - Within `BOSS_LEASE_TTL_SECONDS` (60s), surviving workers reclaim expired leases with a higher `fence_epoch`, restore from the last stage checkpoint, and complete all runs with **0 dropped runs and 0 duplicate receipts**.
3. **Leader failover**: If the pod holding a singleton scheduler lease dies, another replica acquires the lease within `30s` with a strictly higher `fencing_token`.
4. **Budget Governor Override Verification**: When a project/org budget policy transitions to `red`, verify worker scaling clamps to `0` (`boss.ai/budget-governor-wins: "true"`) regardless of pending queue depth.
