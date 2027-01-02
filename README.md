<p align="center">
  <img src="docs/community/assets/masthead.svg" alt="BOSS: the self-hosted control plane for AI software work" width="100%">
</p>

<p align="center">
  <a href="https://github.com/seanventures/boss/releases/tag/v1.5.5"><img alt="Release v1.5.5" src="https://img.shields.io/badge/release-v1.5.5-1aa89a?style=flat-square"></a>
  <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache%202.0-101820?style=flat-square"></a>
  <img alt="Self-hosted" src="https://img.shields.io/badge/deploy-self--hosted-101820?style=flat-square">
  <img alt="Interfaces: web, terminal, CLI, MCP" src="https://img.shields.io/badge/interfaces-web%20%C2%B7%20terminal%20%C2%B7%20CLI%20%C2%B7%20MCP-101820?style=flat-square">
</p>

BOSS is a self-hosted control plane for AI software work. An agent can plan, spend, and change things. BOSS makes a person review the plan, the result, and the cost, and keeps the receipt.

## Who it is for

A technical founder who will run BOSS on a server they administer. You should be comfortable with one Linux machine, Docker, a GitHub repository you are allowed to change, and a diff. The people you invite share that install. It is not a hosted service.

Students installing BOSS on their own laptop for a class or competition: start with the [student starter kit](docs/students/STARTER-KIT.md) (printable [one-pager](docs/students/QUICKSTART.md)).

Credentials stay on the machine. A call to a hosted model sends that provider the authentication and the task data the call needs. A local model can keep inference on the machine.

## The shortest path

1. Install the latest release.
2. Claim the install.
3. Connect a repository.
4. Connect a model.
5. Open one pull request.

The [quickstart](docs/community/QUICKSTART.md) is those steps. A hostname and TLS are in the [hostname guide](docs/community/hostname.md). Passkeys, passwords, and an SSH tunnel are in [sign-in](docs/community/CONSOLE_AUTH.md). A company network (a proxy, TLS inspection, internal package mirrors) is in [enterprise network](docs/community/ENTERPRISE_NETWORK.md), and a Mac without Docker Desktop in [Colima](docs/community/COLIMA.md). On Windows, with Docker Desktop and no Linux distribution to install, run `install.ps1` from PowerShell: see [Windows](docs/community/WINDOWS.md).

You need Git on the install machine. If GitHub asks you to sign in, use an account that can read the repository. On Ubuntu or Debian without Git, first run `sudo apt-get update && sudo apt-get install -y git`.

```bash
(
  set -e
  git clone --branch v1.5.5 https://github.com/seanventures/boss.git boss-release
  cd boss-release
  BOSS_RELEASE_COMMIT="$(git rev-parse HEAD)"
  ./install.sh --dir "$PWD" --ref "$BOSS_RELEASE_COMMIT"
)
```

That is the latest release, [v1.5.5](https://github.com/seanventures/boss/releases/tag/v1.5.5). Use a new directory named `boss-release`. The command stops if the clone fails, and it pins the install to that commit. Continue from `cd boss-release`. Services listen on the machine itself. Add `--console-origin https://boss.example.com`, with your hostname, when the console will be opened from somewhere else. Omit it to open `http://localhost:3000` on the install machine.

`boss upgrade` writes a backup (database, keys, artifacts, and the local repositories volume that holds unpublished local projects' code), then moves to a later release. `boss upgrade --to REF` picks the release. `boss uninstall` stops BOSS and keeps the data. Ports, flags, and recovery are in the [installer guide](scripts/install/README.md).

Upgrade note: BOSS acts on its own approval cards in development and asks you in production. The installer writes `BOSS_INSTALL_TIER` (`dev` on a Mac with no public `--console-origin`, `prod` on a server or a `remote.sh` host); a Linux laptop or a dev VM passes `--install-tier dev`.

The copy at [boss.sean.network/install.sh](https://boss.sean.network/install.sh) is published separately. This page does not treat it as the release above. The manual in this repository is the source. The [hosted docs](https://boss.sean.network/docs/) are published separately too.

The installer targets Ubuntu 22.04/24.04 and Debian 12/13, and it can set up Docker. The [BOSS Community 1.5.5 release notes](docs/community/RELEASE_NOTES_v1.5.5.md) say what it adds. Release gate 2026-12-20: plumbing 20/20, engines 21/21, onboarding_chain 30/30 on main 4d81dfdb6; CI, core-smoke and CodeQL green on main; security re-scan of the release. Read the notes, and what they say was not checked, before you rely on a path.

Memory, measured as what Docker is given (Docker Desktop: Settings › Resources):

| | Docker memory | What you get |
|---|---|---|
| **Run packs** | 8 GB minimum | The console, packs and apps (previews, deploys). Builds with agents do not fit: a build that outgrows the API's share is stopped instead of slowing the machine down, and install and the System Doctor say so. |
| **Build with agents** | 10 GB minimum, 16 GB recommended | Everything above, plus building and changing apps with agents (one build and its tests beside the control plane at 10 GB; several at once from 16 GB). |

The installer sizes every container's memory cap from what Docker has (8, 16 and 32 GB profiles), so the caps add up to the machine with headroom. A cap you set in `.env` is kept, and so is every cap the installer wrote: set Docker's memory **before** you install. If you raise it later, delete the `BOSS_*_MEM_LIMIT=` lines from `.env` and run `boss update`. Docker Desktop gives Docker part of the machine's memory, not all of it: on a Mac raise it in Settings › Resources; on Windows (WSL 2) see [Windows](docs/community/WINDOWS.md). See [Sizing](scripts/install/README.md#sizing).

Disk: a first install needs about 21 GB free, and the installer checks this before it starts. A running install uses about 20–30 GB and cleans up after itself; `boss doctor` shows where the space goes. See [the disk budget](docs/operations/DISK_BUDGET.md).

## What you get

A governed workflow gives you four records.

- **A plan you can read,** before the work runs.
- **A budget reservation before work.** The reservation is an estimate. It is not a cap on a provider's invoice. Admission can refuse more work. Review held and uncertain exposure before you continue.
- **An approval when it matters.** Gated steps wait, with the context for the decision. BOSS proposes changes to itself as pull requests and config diffs, not as silent writes.
- **A receipt after.** The receipt and its dedupe key identify an attempt. A dedupe key does not make every provider idempotent. An ambiguous provider outcome needs reconciliation before a retry.

A failure is retried, dead-lettered, or escalated to a person. It is not dropped.

A release is not a promise that every path is qualified.

No telemetry collector is set, so the daily heartbeat sends nothing until you set one (`BOSS_TELEMETRY_URL`, or in Govern › Sharing). "Improve BOSS" is off unless you turn it on. `BOSS_TELEMETRY=off` or `DO_NOT_TRACK=1` sends nothing, heartbeat included. [What a payload can contain](docs/product/RUN_SCORECARDS.md).

The console, the Metatron terminal, the CLI, and MCP call the same API. [How they fit](docs/community/interfaces.md).

Metatron, the terminal, is a single Rust binary (`metatron`, no Python needed), the only BOSS CLI client. `boss metatron` installs it from the latest [release](https://github.com/seanventures/boss/releases) on first use. Every release archive and its `SHA256SUMS` carry a GitHub artifact attestation (Sigstore, keyless), and the installer checks both the SHA-256 and, when `gh` is installed, the attestation. To check a download yourself:

```sh
gh attestation verify metatron-<version>-<os>-<arch>.tar.gz --repo seanventures/boss
```

[Terminal and API](docs/community/TERMINAL_API.md#the-rust-binary-no-python-required) has the install options.

## Where to go next

- [Documentation](https://boss.sean.network/docs/)
- [Onboard partner configs on your own API gateway](docs/community/ONBOARD_PARTNER_CONFIGS.md): the "Onboard a config file" workflow on your gateway's repository.
- The [fifteen example workflows](examples/README.md). Installing an example, or an agent definition, does not start work.
- [Contributing](CONTRIBUTING.md)
- [Apache License 2.0](LICENSE). Other components keep their own licenses ([notices](THIRD-PARTY-NOTICES.md)).
- Report security issues privately through [GitHub private vulnerability reporting](https://github.com/seanventures/boss/security/advisories/new), not a public issue. See [SECURITY.md](SECURITY.md). Security and procurement reviews: the [enterprise evidence pack](docs/enterprise/README.md). Project spaces follow the [Code of Conduct](CODE_OF_CONDUCT.md).
