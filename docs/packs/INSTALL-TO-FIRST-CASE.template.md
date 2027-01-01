# <Pack name>: install to first case in 1 hour

<!--
TEMPLATE (Phase 6). Copy this file to packs/<pack-id>/docs/INSTALL-TO-FIRST-CASE.md, replace every
<placeholder>, delete these comments, and list the guide in the pack's boss-pack.yaml `docs`.
Rules for the guide:
  * One hour, end to end, for a person who has not used BOSS, on a reference deployment
    (docs/deploy/). Each step states its time budget in its heading, and the budgets add up to 60.
  * Every command is copied from a run of this guide on a clean machine. Where a step has not been
    walked on a given deployment (Kubernetes, air-gapped), say so in "What was not tested".
  * Synthetic data only: the pack's seed data and mock providers. No real customer, company or
    person names; example addresses are 192.0.2.x and hosts are *.example.
  * Customization goes through the onboarding agent and the configuration overlay, never a fork
    (docs/packs/FORMAT.md, docs/packs/ONBOARDING-AGENT.md).
  * Each step ends with a check the reader can see ("you should see ..."), so a failure is found
    at the step that caused it.
-->

**Outcome:** by the end you have <Pack name> installed on BOSS, configured for your team by the
onboarding agent, its acceptance tests passing, and a first <case / claim / dispute / obligation>
worked from intake to <decision> with its evidence pack exported.

| | |
|---|---|
| Pack | `<pack-id>` version `<x.y.z>` |
| Tested on | <Single VM, 16 GB, date, BOSS release> |
| Time | 60 minutes (the budget of each step is in its heading) |
| You need | <e.g. the person who approves limits; a browser> |

## Before you start (5 min)

- A machine for a [reference deployment](../deploy/README.md): **<minimum profile, e.g. 8 GB to
  run the pack; 16 GB if you will customize it with governed builds>**
  ([sizing](../deploy/SINGLE_VM.md#sizing-8-16-and-32-gb)).
- A model BOSS can use: a hosted key, a coding subscription, or a local model (air-gapped:
  local only).
- <Anything the pack needs: a sample file, a role holder, the mock provider it uses>.
- **Check:** `docker info` answers and shows at least <N> GB of memory.

## 1. Install BOSS (15 min)

Single VM, following the [README](../../README.md#the-shortest-path):

```bash
(
  set -e
  git clone --branch v<release> https://github.com/seanventures/boss.git boss-release
  cd boss-release
  BOSS_RELEASE_COMMIT="$(git rev-parse HEAD)"
  ./install.sh --dir "$PWD" --ref "$BOSS_RELEASE_COMMIT"
)
```

Kubernetes: [KUBERNETES.md](../deploy/KUBERNETES.md). Air-gapped:
[AIR-GAPPED-INSTALL.md](../enterprise/AIR-GAPPED-INSTALL.md).

- Open the console, claim the install, connect the model (Setup › Models).
- **Check:** `boss doctor` is green and its memory line says "room to run packs" (or "to build
  with agents").

## 2. Install the pack (5 min)

```bash
<the install command or console path, e.g. Packs › Import › packs/<pack-id>/boss-pack.yaml>
```

- BOSS verifies the pack's checksum (and signature, when `BOSS_PACK_VERIFY_KEY` is set) and
  refuses a pack that was modified after it was sealed.
- **Check:** <Packs › <Pack name> shows "installed", version x.y.z, and the seed data loaded: N
  synthetic <alerts/claims/...>>.

## 3. Connect (10 min)

The pack's integrations, with the mock providers it ships first:

| Integration | For the first case | Later, for real |
|---|---|---|
| <connector, e.g. alert source> | <mock provider> (already on) | <how to connect the real one; a BOSS connection, never a key in the overlay> |
| <...> | | |

- **Check:** <the integration's status in the console, or a test event arriving>.

## 4. Configure with the onboarding agent (10 min)

Open the pack's onboarding conversation (<where>) and answer the agent's questions. It previews
every change in plain words and writes only what you confirm, into the configuration overlay:

- roles and teams: <e.g. analyst, reviewer, approver>;
- approval limits: <e.g. the amount above which four-eyes applies>;
- SLAs and queues: <...>;
- fields, forms and branding: <...>.

What the overlay cannot express (a new screen, a rule in code) the agent files as a governed
build: <tier 2 for configuration-level work; tier 3, with a signed plan and two approvals, for
anything touching approvals, payments, authentication or data retention>.

- **Check:** the overlay shows your values (<where>); nothing outside the pack's `overlay_schema`
  was accepted.

## 5. Acceptance (5 min)

Ask the onboarding agent to run the acceptance tests, or <command/console path>.

| Acceptance test | What it proves |
|---|---|
| `<id>` | <from boss-pack.yaml acceptance_tests> |
| `<id>` | |

- **Check:** every test is MET. A MISSING test names what is missing and how to fix it; fix it
  and run them again before going on.

## 6. Your first case (10 min)

Walk one synthetic <case> from intake to <decision>:

1. <Intake: e.g. load the sample alert file / submit the FNOL form>. You should see <...>.
2. <Triage / assignment>. You should see <...>.
3. <Investigation: the AI assistant drafts; a person decides>. You should see <...>.
4. <Decision under maker-checker>. You should see <...>.
5. <Export the evidence pack (PDF + JSON) and the audit trail>. You should see <...>.

- **Check:** the evidence pack verifies offline (`<verifier command>`), and the audit export lists
  every action above with who did it and when.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| The pack install is refused: `pack_integrity_refused` | the pack was changed after sealing | re-download the pack; never edit `boss-pack.yaml` in place (use the overlay) |
| A build is stopped for memory | the host is on the 8 GB profile | run the pack without builds, or move to 16 GB ([sizing](../deploy/SINGLE_VM.md#sizing-8-16-and-32-gb)) |
| <pack-specific symptom> | <cause> | <fix> |

## What was not tested

<State exactly which deployments this guide was walked on and which it was not (for example:
"walked on a single 16 GB VM on <date>; not walked on Kubernetes or air-gapped"), and any step
whose check was not observed.>
