# Air-gapped install

How to install and run BOSS on a network with **no outbound internet**: what must be mirrored
inside the boundary, how each piece is pointed at the mirror, what still works, and what breaks
by design. This builds on [Enterprise network](../community/ENTERPRISE_NETWORK.md), which
documents every setting named here — read it first; this page is the no-internet-at-all profile
of those settings.

BOSS phones nobody home on its own: there is no update check, Sentry sampling is 0.0 by default,
the "Improve BOSS" heartbeat has **no default collector** (`BOSS_TELEMETRY_URL` unset sends
nothing; `BOSS_TELEMETRY=off` or `DO_NOT_TRACK=1` disables it and blocks the person-initiated
"send a self-fix upstream" path too). See
[Architecture and data flows](ARCHITECTURE_AND_DATA_FLOWS.md) §"What leaves". So an air-gapped
BOSS is a mirroring problem, not a telemetry problem.

## What needs the network, and what stands in for it

| Needs the internet on a stock install | Inside the boundary instead | Setting |
| --- | --- | --- |
| Base image pulls (Docker Hub; `FROM` lines are digest-pinned) | A pull-through registry mirror, or `docker save`/`docker load` the images across the gap | Docker daemon `registry-mirrors` (see [Docker's own downloads](../community/ENTERPRISE_NETWORK.md#dockers-own-downloads-base-images)) |
| apt, npm, pip, Go, Maven/Gradle, Playwright browsers, JDK/Go toolchains — at image build and in every sandboxed run | Artifactory/Nexus-style internal mirrors | `BOSS_NPM_REGISTRY`, `BOSS_PIP_INDEX_URL`, `BOSS_GOPROXY` (+`BOSS_GOSUMDB` proxy), `BOSS_MAVEN_MIRROR`, `BOSS_PLAYWRIGHT_DOWNLOAD_HOST`, `BOSS_TOOLCHAIN_MIRROR_URL`; credentials via `BOSS_*_CREDENTIAL_REF` / BuildKit secret files |
| Model APIs and coding subscriptions (Anthropic, OpenAI, Codex/Claude Code/Grok sign-in) | A **local model**: Ollama on the host, or any OpenAI-compatible server inside the network | Console **Local** source; `OLLAMA_BASE_URL`; `BOSS_MODEL_PRIVATE_SERVERS` for a private-address server (see [Model connections](../community/MODEL_CONNECTIONS.md)) |
| github.com | GitHub Enterprise Server or self-hosted GitLab inside the boundary | `BOSS_GITHUB_WEB_URL`/`BOSS_GITHUB_API_URL`/`BOSS_GITHUB_GIT_URL`, or `BOSS_GITLAB_BASE_URL` + `BOSS_GITLAB_REPOS` |
| TLS to all of the above (internal CAs) | The company root CA, added — never replacing — the public bundle | `BOSS_EXTRA_CA_FILE` |
| Email links/codes, SMTP | An internal SMTP relay | [Sign-in setup](../community/SIGN_IN_SETUP.md#2-email-smtp) |
| SSO | An internal IdP (Keycloak, ADFS, ...): OIDC and SAML work entirely inside the boundary, SCIM included | [SSO](SSO.md) |

The sandbox fence stays on. For a fence that allows **only** your internal hosts, set
`BOSS_EGRESS_CONNECT_DEFAULTS=off` and list the mirrors in `BOSS_EGRESS_CONNECT_ALLOW`; an
internal host on a private address needs its exact name in `BOSS_EGRESS_PRIVATE_ALLOW` (explicit,
no wildcards; loopback, link-local, metadata and BOSS's own networks are still refused). Never
turn the fence off to reach a mirror — allow the host.

## Install sequence across the gap (building inside the gap)

Two paths: build BOSS's images inside the gap against your mirrors (this section), or carry
prebuilt images across and install with no build and no outbound call
([Install from an image bundle](#install-from-an-image-bundle-no-build-no-outbound-call), the
simpler one when you have no base-image and package mirrors yet).

1. **Stage the artifacts** on a connected machine: the BOSS source tree; the base images
   (`docker save`) or a seeded pull-through mirror; the package mirrors primed with what your
   stacks use; for a local model, the Ollama install artifact and `ollama pull <model>` run on a
   connected machine, then copy the model store (`~/.ollama`) across.
2. **Export the network block** before running the installer, as in
   [Enterprise network § Set it up](../community/ENTERPRISE_NETWORK.md#set-it-up): the mirror
   URLs, `BOSS_EXTRA_CA_FILE`, `BOSS_EGRESS_CONNECT_DEFAULTS=off` plus your allowlist, and — with
   no proxy at all — leave `BOSS_UPSTREAM_PROXY` empty. Add `BOSS_TELEMETRY=off` to make
   "nothing leaves" a setting rather than a side effect of the gap.
3. **Run `./install.sh`.** The image build needs only the Docker daemon (base images from your
   mirror or pre-loaded) and the package mirrors. The TLS preflight will read your internal CA;
   give it the root. A host the preflight cannot reach is reported as a note, not a failure.
4. **`boss doctor`** checks the block and asks the fence, from inside `boss-egress`, whether each
   configured registry answers. Then **validate one full dependency install in a sandboxed run**:
   mirrors do not rewrite everything (lockfiles can pin `registry.npmjs.org` URLs, scoped
   registries and install scripts can point elsewhere) — a run that needs an unmirrored host
   fails with a 403 that names the host and the setting.
5. **Connect the model**: console → **+ Add a model → Local** (Ollama or an internal
   OpenAI-compatible URL), and assign jobs under **Who does what**. `boss connect ollama` does
   the same from the shell.
6. **Identity**: claim the install, set up SSO/SCIM against the internal IdP, and set the org's
   [data-residency tag](AUDIT-EXPORT.md#the-org-data-residency-setting) — on an air-gapped
   install the tag documents the boundary your network already enforces.

## Install from an image bundle (no build, no outbound call)

The sequence above builds BOSS's images inside the gap, which needs a base-image mirror and every
package mirror. The bundle path needs neither: the images are built once on a connected machine,
carried across, and installed with **no outbound call at all**. The scripts are in `deploy/airgap/`.

**On the connected machine** (the same release, installed once with `./install.sh`, so BOSS's own
images exist locally):

```bash
deploy/airgap/export-images.sh --out /media/transfer/boss-bundle --source
```

It saves every image of `deploy/airgap/images.txt` (BOSS's own images as built here, and the
pinned third-party ones, pulled here) into `boss-images.tar`, writes this checkout as
`boss-source.bundle` (`--source`), the Helm chart as `boss-chart.tgz` when `helm` is installed,
and a `SHA256SUMS` of all of it. `--only-core` leaves out the optional services (mailpit,
registry, the Infisical secret store, the runner sidecar). `images.txt` is generated from
`scripts/install/community-compose.yml` (`deploy/gen_reference.py`), so it always names what this
release runs.

**Inside the gap, single VM:**

```bash
deploy/airgap/import-images.sh --bundle /media/transfer/boss-bundle   # checksums, docker load
git clone /media/transfer/boss-bundle/boss-source.bundle boss-release && cd boss-release
# the network block of step 2 above (mirrors, CA, your allowlist), plus:
export BOSS_TELEMETRY=off BOSS_EGRESS_CONNECT_DEFAULTS=off
BOSS_PRELOADED_IMAGES=1 ./install.sh --dir "$PWD" --no-install-deps --no-discover \
  --no-local-model --skip-model-key --yes
deploy/airgap/offline-check.sh --env .env --images
```

- `import-images.sh` checks every file against `SHA256SUMS` first and loads nothing from a bundle
  that fails. It never pulls.
- `BOSS_PRELOADED_IMAGES=1` makes `install.sh` check that every image it would build is loaded
  (and stop, naming the missing ones and `import-images.sh`, when one is not), then skip the image
  build and the network preflight that probes public hosts for it. Nothing falls back to a build.
- `offline-check.sh` reads `.env` without printing any value and fails on each setting that would
  send something out: telemetry not off, a telemetry URL, the fence's public defaults on, an
  upstream proxy, a hosted-model key. With `--images` it also checks every image is loaded. It
  opens no connection itself.
  When it names a setting the installer did not carry into `.env` (for example `BOSS_TELEMETRY`),
  add that line to `.env` and run the same `BOSS_PRELOADED_IMAGES=1 ./install.sh ...` again: a
  re-run keeps the data and, in this mode, still builds and pulls nothing.
- Docker must already be installed (`--no-install-deps`: the installer would otherwise fetch it).
- Connect a local model (step 5 above); hosted models and coding subscriptions do not work here.

**Inside the gap, a local registry** (for Kubernetes, or several VMs):

```bash
deploy/airgap/import-images.sh --bundle /media/transfer/boss-bundle     # loads registry:2.8.3 too
deploy/airgap/local-registry.sh start --addr 0.0.0.0:5000               # --pull never
deploy/airgap/import-images.sh --bundle /media/transfer/boss-bundle \
  --registry registry.airgap.example:5000
```

`local-registry.sh` runs the `registry:2.8.3` image from the bundle with `--pull never`, data in a
Docker volume. It serves plain HTTP: configure the nodes' container runtime to trust it as an
insecure registry, or put TLS in front of it with your internal CA. `import-images.sh --registry`
tags and pushes every image there (BOSS's own images also under the chart's appVersion tag) and
refuses a public registry (Docker Hub, ghcr.io, quay.io, gcr.io, ECR Public, MCR, registry.k8s.io)
as the target.

### Kubernetes

```bash
helm upgrade --install boss /media/transfer/boss-bundle/boss-chart.tgz --namespace boss \
  -f values-size-16gb.yaml -f values-airgapped.yaml \
  --set global.imageRegistry=registry.airgap.example:5000
```

`deploy/helm/boss/values-airgapped.yaml` takes every image from `global.imageRegistry`, sets
`BOSS_TELEMETRY=off` and `BOSS_EGRESS_CONNECT_DEFAULTS=off`, turns object storage off (or point it
at an S3-compatible store inside the boundary), and sets the NetworkPolicies to
`egressProxyOnly` with no internet rule: only `egress` and `model-gateway` may reach anything
outside the cluster, and only the internal CIDRs you list in `componentNetworkPolicy.privateAllow`
(Git server, mirrors, model server). The rest of the Kubernetes setup (namespace, Secrets,
storage) is [Kubernetes](../deploy/KUBERNETES.md).

### What the bundle path proves, and what it does not

Checked in CI, offline (`scripts/tests/test_reference_deployments.py`, against a fake `docker`
that records every call): export never pulls BOSS's own images and stops naming a missing one;
import never pulls, pushes only to the registry given, refuses a public registry and a bundle whose
checksums fail; the local registry runs with `--pull never`; `offline-check.sh` names each way out
without printing a value; `install.sh`'s preloaded mode checks the images before the build step and
guards the network preflight; the air-gapped Helm values pull every image from the local registry
and open no internet rule. **Untested:** the scripts against a real Docker daemon, an install with
`BOSS_PRELOADED_IMAGES=1` on a disconnected machine (the post-install checks and `boss update`
were written for a connected host; an upgrade inside the gap is a new bundle and the same install
command), and the chart on a disconnected cluster.

## What works, degraded or not at all

**Works unchanged:** the console and API, named accounts, SSO/SAML/SCIM against an internal IdP,
builds/previews/verification against the mirrors, self-hosted Git, the security audit log and its
[exports and evidence bundles](AUDIT-EXPORT.md) (the offline verifier was built for exactly this:
it needs no network), workflows, deploys to targets inside the boundary.

**Degraded:**

- *Models.* Local models carry every job, but quality tracks the model you can host. Jobs that
  are defined to run on a Claude Code subscription — discovery **web research** above all — are
  recorded as **skipped with the reason**; the run continues. Web-intel tools refuse intranet
  addresses by design, and with no outside DNS there is nothing for them to study.
- *GitHub flows* work against GHES/GitLab; anything that is github.com-specific (public repo
  search, the public marketplace of other people's repos) has nothing to talk to.
- *Ollama model updates* mean carrying new model files across the gap.

**Not at all (by design):**

- coding **subscriptions** (Codex, Claude Code, Grok Build): their sign-in is the provider's own
  login on the provider's servers;
- hosted model **API keys** (Anthropic, OpenAI, Gemini, xAI, OpenRouter);
- **"Send to BOSS team"** (self-fix upstream): it creates a public PR on github.com, and is
  blocked under `BOSS_TELEMETRY=off` anyway — the local patch export still works, carried across
  the gap by hand;
- the **HIBP** breached-password check (off by default) and any connector whose service lives
  outside (Datadog/Sentry/Langfuse exporters stay off or point at internal collectors).

## Honesty box: what is proven, what is not

The mirror settings, the fence, the CA plumbing, self-hosted Git and the refusal messages are
covered by tests against local fakes (see
[Enterprise network § What is proven](../community/ENTERPRISE_NETWORK.md#github-enterprise-server)
and `engine/tests/test_egress_enterprise_fence.py`, `test_egress_self_hosted_git.py`,
`test_open_model_lane_conformance.py` for the local-model lane). A **fully disconnected** install
— no DNS, no route out at all — is not exercised in CI; expect to spend your first day on mirror
gaps that `boss doctor` and the fence's named 403s will point at, one host at a time. Keep
company URLs, certificates and `.env` files out of public issues when you report one.
