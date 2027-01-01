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

## Install sequence across the gap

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
