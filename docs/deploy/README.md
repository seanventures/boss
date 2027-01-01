# Reference deployments

Three ways to run BOSS, each with sizing guidance and a statement of what has been validated.

| Deployment | Use it when | Guide | Validated |
|---|---|---|---|
| **Single VM** | the default: one Linux machine, Docker, the installer | [SINGLE_VM.md](SINGLE_VM.md) | the release gate installs it on a clean VM every release; the sizing table is generated from the installer's plan and checked in CI |
| **Kubernetes** | you run a cluster and want BOSS in it | [KUBERNETES.md](KUBERNETES.md), chart `deploy/helm/boss/` | CI lints, renders and kubeconform-validates the chart and checks the rendered objects; **untested on a live cluster** |
| **Air-gapped** | no outbound internet at all | [AIR-GAPPED-INSTALL.md](../enterprise/AIR-GAPPED-INSTALL.md), scripts `deploy/airgap/` | CI runs the export/import scripts against a recording fake Docker and checks the installer's preloaded mode; **a fully disconnected install is untested** |

## Sizing at a glance

All three use the same three profiles, from `engine/boss_engine/services/host_sizing.py`:

| Profile | What fits | Single VM | Kubernetes |
|---|---|---|---|
| 8 GB | run solution packs and apps; no agent builds | the installer picks it below 15 GB | `values-size-8gb.yaml` |
| 16 GB | build with agents (one build beside the control plane) | 15–28 GB | `values-size-16gb.yaml` |
| 32 GB | several builds at once | 28 GB and more | `values-size-32gb.yaml` |

Per-container numbers: [Single VM § Sizing](SINGLE_VM.md#sizing-8-16-and-32-gb).

## After the install

Each solution pack has an "install to first case in 1 hour" guide, written from
[the template](../packs/INSTALL-TO-FIRST-CASE.template.md).

## What "validated" does not cover yet

The Phase 6 exit criterion ([roadmap](../packs/ROADMAP.md)) is that each reference deployment
installs from its docs on a clean machine in CI or the cloud and passes the pack acceptance tests.
The single VM meets the install half through the release gate. Kubernetes and the fully
disconnected install need a cluster and an isolated network run that are not part of CI yet; until
they are, they are documented as untested, and the gaps are listed in each guide.

## Regenerating

```bash
python3 deploy/gen_reference.py          # after a host_sizing.py or compose change
python3 deploy/gen_reference.py --check  # what CI runs
deploy/helm/validate.sh                  # helm lint + template + kubeconform (needs both on PATH)
```
