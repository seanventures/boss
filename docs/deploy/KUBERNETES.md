# Reference deployment: Kubernetes

The Helm chart at `deploy/helm/boss/` runs every service the single-VM install runs
(`scripts/install/community-compose.yml`), sized from the same 8, 16 and 32 GB profiles, with every
credential taken from Secrets you create and NetworkPolicies that mirror the sandbox fence.

> **Validation status.** CI lints the chart (`helm lint --strict`), renders it for eight
> combinations of values files and validates every manifest with **kubeconform** against the
> Kubernetes 1.30 schemas (`deploy/helm/validate.sh`, CI job `deploy`), and
> `scripts/tests/test_reference_deployments.py` checks the rendered objects (below). **The chart
> has not been installed on a cluster: an actual install, pods starting, the fence inside a pod,
> the build runner's shared volume and the pack acceptance tests on Kubernetes are untested.**
> Treat a first install as a pilot and expect to adjust it. The single VM is the tested path.

## What runs

| compose service | Kubernetes | On by default |
|---|---|---|
| `api` | Deployment `<fullname>-api` (templates/api-deployment.yaml) | yes |
| `worker` | Deployment `<fullname>-worker` (+ per-version pools) | yes |
| `db` | the `postgres` subchart (StatefulSet, `postgres.enabled`) **or** an external Postgres (`externalPostgres`) | external |
| `build-runner` | Deployment `build-runner` | yes |
| `egress`, `model-gateway`, `mcp-tools`, `kg-mcp` | one Deployment + Service each | yes |
| `web` (the console) | Deployment + Service `web` | yes |
| `build-services` | Deployment `build-services` (in-memory data, as compose's tmpfs) | yes |
| `prometheus`, `grafana` | Deployments with a volume each | yes |
| `runner`, `db-test`, `mailpit`, `registry`, `infisical`, `infisical-redis` | one Deployment each | no (compose profiles) |

Components are entries of `components:` in `values.yaml`, rendered by `templates/components.yaml`;
each names its `composeService`, and a test fails when compose gains a service the chart does not
cover, or when a component's image or command differs from compose's.

## Sizing

| File | For | What it sets |
|---|---|---|
| `values-size-8gb.yaml` | one 8 GB node | run packs and apps; no agent builds (the build runner gets what is left: 461 MB) |
| `values-size-16gb.yaml` | one 16 GB node | build with agents (the default for a team) |
| `values-size-32gb.yaml` | one 32 GB node | several builds at once |
| `values-ha.yaml` | several nodes | the HA control plane: replicas, PDBs, autoscaling, external Postgres + Redis |

The size files are **generated** from `engine/boss_engine/services/host_sizing.py` by
`deploy/gen_reference.py` (CI fails when they drift), with the same caps as a single VM of that
size (see [Single VM § Sizing](SINGLE_VM.md#sizing-8-16-and-32-gb)). Each container's memory limit
is its compose cap; its request is a quarter of it (half for Postgres), so a profile schedules on
one node of that size and the limits stay ceilings. On Kubernetes the builds run in the
`build-runner` pod, so the compose api's share is split: the api pod keeps the control plane's
floor (1024 MB) and the build runner gets the rest. CPU requests and limits are the values.yaml
ones; set them for your nodes.

## Before you install

1. **A namespace with the `privileged` Pod Security level.** The `build-runner` (and `runner`)
   pods start as root with `NET_ADMIN`, only to fence the sandbox uids' network with iptables, and
   then drop to the `boss` user for good — the same boundary as compose
   (`scripts/sandbox/entrypoint.sh`). The `baseline` and `restricted` levels refuse `NET_ADMIN`.

   ```bash
   kubectl create namespace boss
   kubectl label namespace boss pod-security.kubernetes.io/enforce=privileged
   ```

2. **A ReadWriteMany storage class** (NFS, EFS, Filestore, Azure Files, CephFS) for the shared
   volumes (`sharedVolumes:`): the api writes build requests the build runner answers, and both
   write the repositories and sandboxes. On a single node `sharedVolumes.accessMode=ReadWriteOnce`
   works.

3. **Images in a registry the nodes can pull from.** The chart runs the images the installer
   builds (`boss-community-api`, `-worker`, `-egress`, `-mcp-tools`, `-web`, `-runner`, `-db`,
   tagged with the chart's appVersion) and the pinned third-party ones. Build them once with
   `./install.sh` on a build machine, then push them with
   `deploy/airgap/export-images.sh --out DIR` and
   `deploy/airgap/import-images.sh --bundle DIR --registry registry.example:5000`, and set
   `global.imageRegistry=registry.example:5000`.

4. **Postgres.** Either an external Postgres 16 with pgvector and Apache AGE
   (`externalPostgres.host`, `networkPolicy.postgresCidr`), or the in-chart subchart
   (`postgres.enabled=true`, `externalPostgres.host=<release>-postgres`).

## Secrets

The chart renders **no Secret**: every credential is a `secretKeyRef` to a Secret you create (a test
fails if a credential-named variable ever gets a literal value). Create them with your secret
manager (External Secrets, Sealed Secrets, Vault) or, for a pilot, `kubectl`:

| Secret (value that names it) | Keys |
|---|---|
| `boss-postgres-credentials` (`externalPostgres.existingSecret`) | `database-url` |
| `boss-master-key` (`secrets.existingMasterKeySecret`) | `master.key` (32 random bytes, base64) |
| `boss-credentials` (`credentials.existingSecret`) | `BOSS_CONSOLE_SESSION_SECRET` (required), `BOSS_API_KEY`, `BOSS_EGRESS_SERVICE_KEY` (the api ↔ egress key), `BOSS_KG_MCP_HTTP_TOKEN`, `BOSS_MCP_TOOLS_TOKEN`, `BOSS_BUILD_SERVICES_PASSWORD`, `BOSS_DB_PASSWORD` (the subchart's owner), `BOSS_APP_DB_PASSWORD`, and any model or Git key you use (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `BOSS_GITHUB_TOKEN`, ...) |

```bash
kubectl -n boss create secret generic boss-credentials \
  --from-literal=BOSS_CONSOLE_SESSION_SECRET="$(openssl rand -hex 32)" \
  --from-literal=BOSS_API_KEY="$(openssl rand -hex 24)" \
  --from-literal=BOSS_EGRESS_SERVICE_KEY="$(openssl rand -hex 32)" \
  --from-literal=BOSS_KG_MCP_HTTP_TOKEN="$(openssl rand -hex 24)" \
  --from-literal=BOSS_MCP_TOOLS_TOKEN="$(openssl rand -hex 24)" \
  --from-literal=BOSS_BUILD_SERVICES_PASSWORD="$(openssl rand -hex 24)" \
  --from-literal=BOSS_DB_PASSWORD="$(openssl rand -hex 24)" \
  --from-literal=BOSS_APP_DB_PASSWORD="$(openssl rand -hex 24)"
```

Every key except those in `credentials.required` is optional (`optional: true`), so a key you do
not use is simply absent. `credentials.refs` points one variable at another Secret:
`credentials.refs.OPENAI_API_KEY={name: model-keys, key: openai}`. Hex passwords keep database
URLs free of characters that need escaping.

## Install

```bash
helm upgrade --install boss ./deploy/helm/boss --namespace boss \
  -f ./deploy/helm/boss/values-size-16gb.yaml \
  --set global.imageRegistry=registry.example:5000 \
  --set postgres.enabled=true --set externalPostgres.host=boss-postgres \
  --set sharedVolumes.storageClass=<your RWX class>
```

Optional services follow compose's profiles: `--set components.runner.enabled=true`,
`components.mailpit.enabled`, `components.registry.enabled`, `components.infisical.enabled` (with
`components.infisicalRedis.enabled`). Expose the console with your ingress controller to the
`<fullname>-web` Service (port 3000; `<fullname>` is the release name when it contains "boss", else `<release>-boss`) and the API's `ingress:` block.

## Network policies

`templates/networkpolicy-components.yaml` mirrors the single-VM egress design
([Enterprise network § The sandbox fence](../community/ENTERPRISE_NETWORK.md#the-sandbox-fence)):

- **Default deny** for every component pod, in and out.
- **In-cluster paths only where compose has them:** each component lists the pods that may call
  it (`networkPolicy.from`); the callers get the matching egress rule. The console (and Grafana)
  also accept the ingress controller (`componentNetworkPolicy.ingressControllerNamespaceSelector`).
- **The internet only for the pods that need it** (`internet: true`: egress, model-gateway,
  mcp-tools, build-runner, runner), on 443, and never to the ranges the fence refuses: private,
  loopback, link-local (cloud metadata) and CGNAT (`componentNetworkPolicy.internet.except`).
  Internal hosts (a Git server, a mirror, a model server) are explicit CIDRs in
  `componentNetworkPolicy.privateAllow` — the counterpart of `BOSS_EGRESS_PRIVATE_ALLOW`.
- **`componentNetworkPolicy.egressProxyOnly=true`** applies the fence's design to BOSS's own pods:
  only `egress` and `model-gateway` may leave the cluster; the api, worker and build runner reach
  models through the gateway and GitHub through egress. This also drops the api's and worker's
  direct HTTPS rule (networkpolicy.yaml). Untested against a live install: an api that calls a
  provider directly (not through the gateway) will be refused, and the rule has to be widened.
- The Postgres subchart admits only this release's pods labelled `boss.ai/database-client=true`.

A NetworkPolicy sees pods, not users: inside the `build-runner` pod the sandbox uids are still
fenced by the pod's own iptables (the entrypoint), as on a single VM.

## What CI checks, and what it does not

| Checked in CI, offline | Not checked (untested) |
|---|---|
| `helm lint --strict` for eight values combinations | installing on a real cluster |
| `helm template` + `kubeconform -strict` (Kubernetes 1.30) of each | pods becoming ready; probes' timings |
| every compose service is a chart component, same image and command | the fence's iptables inside a pod on a CNI |
| no Secret rendered; every credential is a `secretKeyRef` | RWX volumes shared by api and build runner |
| every pod is selected by a default-deny NetworkPolicy | the NetworkPolicies enforced by a CNI (Calico, Cilium) |
| size files equal the host_sizing profiles; each fits its node | the pack acceptance tests on Kubernetes |
| air-gapped values pull only from the local registry, no internet rule | an upgrade from one chart version to the next |

The roadmap's exit criterion for Phase 6 ("each reference deployment installs from its docs on a
clean machine in CI or the cloud, and passes the pack acceptance tests") is therefore **not met for
Kubernetes yet**; it needs a cluster run (kind in CI, or a cloud cluster) that this change does not
include.
