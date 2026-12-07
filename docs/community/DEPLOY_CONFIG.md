# Deploying configuration

A deploy in BOSS ships a built app to a host. Some systems are changed by **configuration alone**: an API gateway that hot-reloads `tenants/<tenant>.yaml`, a feature-flag file, a routing table. `Deploy config` ships files, not an app, with the same governance as a deploy: a ChangeSet, a budget reservation (zero), a person's approval or the environment's policy, a receipt, and a rollback.

## Turning it on

Configuration goes only where the operator says it may. In `.env`:

```
BOSS_CONFIG_DEPLOY_ROOTS=/srv/northgate              # comma-separated; a target's directory must sit beneath one
BOSS_CONFIG_RELOAD_COMMANDS=kill -HUP $(cat gateway.pid)   # one per line (or a JSON list); exact matches only
```

`BOSS_CONFIG_RELOAD_URLS` (comma-separated exact URLs) lists the reload hooks a target may call besides loopback and its own host. All three settings reach BOSS's containers on an install; change `.env`, then run `boss update`.

With no roots set, no config target can be made. A target outside the roots is refused when it is created, when a deployment is planned and again on the machine, against the directory's resolved path (a symlink cannot walk it out). A reload command must be one of the listed commands; a reload URL must be loopback, the target's own host, or listed in `BOSS_CONFIG_RELOAD_URLS`; and a target with any reload is created by a person, never an agent. Config targets are made only with `create_config_target`: `POST /v1/deployments` and the `deployment.target.register` skill refuse `config_dir`. A deployment to production always waits for a person, whatever production's policy says.

## The target

A `config_dir` deployment target is a directory on a host, plus how it is reloaded and how it is checked:

```
create_config_target  app_name="Northgate Gateway"  environment=staging
                      directory=/srv/northgate/staging/config/tenants
                      reload_url=http://127.0.0.1:8081/-/reload      # or reload_command, or neither
                      health_url=http://127.0.0.1:8081/readyz
```

`host_id` names a verified Fleet host (files travel over SSH under the host's pinned key). Without one the directory is on the machine BOSS runs on, which is what a demo gateway in the same compose project needs. One target per app and environment, like any other.

In the console: **Infra › Fleet › + Add › App target › Config folder** has every field: App, Environment, VM, Directory, Health URL, Reload command and Reload URL. Picking a VM shows its **host id** (`dh_…`) with **Copy**, and each machine's drawer lists its host id under FACTS. From a terminal, `boss targets hosts` lists them, and `boss targets add config … --host` takes a host id, a machine's name or its address.

**The health URL must be reachable from BOSS's checks.** The contract tests and the Acceptance Agent may reach only the health URL's host. The Acceptance Agent's sealed sandbox can never reach a loopback address. On an install, `localhost` is BOSS's own container, not the machine your gateway runs on. Use the gateway machine's own address, or `host.docker.internal` for a gateway on the install machine. The form says so as soon as you type a loopback address. A run with a loopback staging target stops its Acceptance step at once and gives this fix, instead of trying every item and getting "no response".

## A folder on the install machine

On an install, BOSS runs in containers. A target with no VM ("This machine") writes inside BOSS's container, which a gateway on the same machine cannot read. To give BOSS a folder on the install machine, make a **dedicated folder** that holds only the gateway's partner files, then name it in `.env`:

```
BOSS_CONFIG_TARGET_DIRS=/srv/gateway-partners       # comma-separated host folders, at most 8
```

Then run `boss update`. Each folder is mounted read-write into BOSS's api and worker at a fixed path, `/var/lib/boss/config-targets/<folder name>`, and becomes a deploy root; you do not also need `BOSS_CONFIG_DEPLOY_ROOTS` for it. A target's directory is the path inside BOSS, below the folder:

| On the install machine | Directory in the target |
| --- | --- |
| `/srv/gateway-partners/staging` | `/var/lib/boss/config-targets/gateway-partners/staging` |
| `/srv/gateway-partners/production` | `/var/lib/boss/config-targets/gateway-partners/production` |

The directory must be below the folder, not the folder itself, because the kept previous versions go beside it.

**Who can reach it.** Only BOSS itself. The mount's parent, `/var/lib/boss/config-targets`, is owned by BOSS and closed to every other user in the container, so a build sandbox cannot even list it. That holds only while builds run as their own users, so the folders are mounted only with `BOSS_SANDBOX_ISOLATION=required`, which is the default. With `auto` or `off`, `boss update` refuses and says why.

**Letting BOSS write it.** BOSS writes as uid 100. On Linux, make the new, dedicated folder writable by that uid and readable by your gateway, and nothing more. For example, with your gateway's group:

```
sudo install -d -o 100 -g <gateway group> -m 2750 /srv/gateway-partners
sudo install -d -o 100 -g <gateway group> -m 2750 /srv/gateway-partners/staging /srv/gateway-partners/production
```

Never change the owner or the group of an existing or wider tree to do this. Docker Desktop on macOS needs no change.

**What is refused.** Nothing is mounted unless you name a folder. `boss update` refuses, and says why, unless every rule holds for the folder's resolved path (a symlink cannot point it elsewhere):

- It is an absolute path to an existing folder, made of letters, digits and `. _ + - /`, with no hidden part, at least two levels deep.
- It is not a system tree: `/etc`, `/usr`, `/var/lib`, `/var/log`, `/var/spool`, `/run`, `/opt/homebrew`, `/System`, `/Library` and the like.
- It is not the top of a home (`/home/<name>`, `/Users/<name>`, `/root`), not `/Users/Shared`, and not your home (or the invoking user's under `sudo`) or a folder above it. Within a home, it is not in `Library`, `bin` or `Applications`.
- It is not BOSS's install folder, a folder inside it, or a folder above it.
- It belongs to root, the install's owner, or uid 100. Everyone cannot write it. It holds no executable file and no home dotfile (`.bashrc`, `.ssh`, `.config` and so on).
- Every folder above it belongs to root or the install's owner and is writable by nobody else. A root-owned sticky folder such as `/tmp` is the exception. Docker looks the folder up again at every restart, so nobody else may swap a folder on the way.

Two folders with the same name are refused, because each is mounted by its name. `scripts/install/config_target_dirs.sh <install folder>` shows what would be mounted. A refused folder never blocks `boss stop`: commands that create no container go on without the mount and warn.

## Check the repository's files before a run

```
boss check-onboarding [PATH] --project <project>      # a working copy (default: here)
boss check-onboarding --default-branch --project <project>
```

This reads `.boss/validators.yaml`, `.boss/rulesets/*.yaml` and `.boss/contract_tests.yaml` with the same readers a run uses, together with this install's sandbox allowlist and the project's config targets. It runs nothing. Each problem is listed with its fix, and the command exits 1 when there is an error. Errors include a file that does not parse, a `run` the sandbox refuses, a script that is not in the repository, a ruleset that is named but missing, a contract test with a `url`, and a loopback health URL. The console and API use the same check: `POST /v1/projects/{id}/onboarding/check`.

If a run finds `.boss/validators.yaml` or its ruleset broken, it stops before the merge. The run page and its report then say **Checker settings broken**, with the file, the line and the fix. If the repository's checker could not run, for example because a module is missing, the file was not judged. The run goes on to a person's merge. The run page, the merge card and every later card, production included, say **Not validated here** and give the reason.

## Deploy, then promote

`deploy_config` takes the files — a map of destination path to content, or a CLI step's `produced_artifacts` (the fixed YAML a `sandboxed_command` skill wrote) — and plans a deployment run:

1. The files are stored as one **bundle** artifact: every byte and every sha256. The ChangeSet and the approval card list the file names and hashes.
2. Staging runs without asking when a person set its policy so (Infra › Deploys › Rules, *Deploy without asking*); otherwise, and always for production unless set otherwise, a decision waits in Approvals. Dual control is honoured.
3. On apply, the previous version of every file is kept beside the directory, under `<parent>/.boss-versions/<directory name>/<run>` (never inside the watched directory), each file is written to a temporary name and renamed into place, the reload runs, and the health URL is probed for up to 30 seconds. A failed reload or health check **restores the kept versions and reloads again**; the run says `rolled_back`.

`promote_config` plans the **same bundle** — the exact bytes staging passed, checked against that deployment's sha256 — to the production target. A promotion to production always waits for a person in Approvals, whatever production's policy says. It refuses a source deployment that did not succeed.

In a workflow the two are the `Deploy config` and `Promote config` steps (captain: the deployment manager). Wire `Deploy config`'s `produced_artifacts` from the CLI step that validated or fixed the file; the step waits on the deployment run like `Deploy` does, so a failed health check fails the step.
