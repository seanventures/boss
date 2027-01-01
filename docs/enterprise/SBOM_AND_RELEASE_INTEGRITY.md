# SBOM and release integrity

> **Superseded:** releases now carry CycloneDX SBOMs for every image and package, a cosign-signed
> `SHA256SUMS` and build-provenance attestations ([.github/workflows/release.yml](../../.github/workflows/release.yml)).
> See [docs/security/SUPPLY_CHAIN.md](../security/SUPPLY_CHAIN.md). This page records the earlier state.

What exists today to show that a BOSS install runs the code the project released, and what does
not exist yet. Checked against `main` at `v1.0-rc10.39`. Line numbers are on that commit.

## How a release reaches a customer

1. A release is a git tag `v1.0-rc*` on `github.com/seanventures/boss`, with release notes in
   `docs/community/RELEASE_NOTES_v1.0-rc*.md`.
2. The bootstrap script resolves the newest release tag (or `BOSS_REF` / `--ref`), downloads that
   tag's `install.sh` over HTTPS only (`--proto '=https' --proto-redir '=https' --tlsv1.2`,
   scripts/install/bootstrap.sh:46 and :67), and runs it.
3. `install.sh` clones the repository at that ref (`git clone --depth 1 --branch <ref>`,
   install.sh:948), or at an exact 40-character commit SHA when one is given (install.sh:939-941).
4. **All BOSS images are built on the customer's machine** from `Dockerfile.community` and
   `scripts/install/db-image/Dockerfile` (compose `build:` entries,
   scripts/install/community-compose.yml:65, :136, :200). No BOSS image is pulled from a registry.

Consequence: there is no vendor-built BOSS image to sign. Integrity rests on the git ref and on the
pins inside the Dockerfiles.

## What is pinned

| Input | How it is pinned | Evidence |
|---|---|---|
| Python base image | Digest of `python:3.11.18-slim-bookworm` (`@sha256:ef56…`, pinned 2026-12-17; the tag and date are in a comment above each `FROM`), plus `apt-get upgrade` at build time | Dockerfile.community, every `FROM python:` and stage `python-base` |
| Node base image | Digest of `node:22.24.0-bookworm-slim` (`@sha256:bb1b…`, pinned 2026-12-17) for the web build, the web runtime and the Node copied into the api/worker image | Dockerfile.community, stages `python-runtime`, `web-builder`, `web` |
| JDK, Maven, Gradle, Go, osv-scanner, ZAP | Version + SHA-256/512 checked with `sha256sum -c` before unpacking | Dockerfile.community:57-63, :81, :85, :112-116, :142, :145, :171-173, :189 |
| Semgrep rules | Content digest | Dockerfile.community:111 |
| Python dependencies | Every top-level requirement pinned with `==` (36 in apps/api, 11 in apps/worker, 27 in engine). **No `--require-hashes`**, and transitive dependencies are resolved at build time, not locked. The Agent SDK layer is constrained to the versions the core layer resolved (`pip freeze` → `-c`). | apps/api/requirements.txt, apps/worker/requirements.txt, engine/requirements.txt; Dockerfile.community:297-342 |
| Console (web) dependencies | `pnpm install --frozen-lockfile` against the committed `pnpm-lock.yaml` (integrity hashes in the lockfile) | Dockerfile.community:602; .github/workflows/ci.yml:108 |
| Bundled CLIs (agent engines, pnpm) | `npm ci` against committed lockfiles | Dockerfile.community:405, :594, :637; scripts/install/cli-lock/package-lock.json, scripts/install/cli-lock/pnpm/package-lock.json |
| Database image | Digest of `postgres:16.16-alpine3.23` (`@sha256:9cd3…`, pinned 2026-12-17) plus `apk upgrade`, pgvector 0.8.1 and AGE 1.6.0; gosu replaced by Alpine's su-exec | scripts/install/db-image/Dockerfile; community-compose.yml |
| Optional third-party images | Tag only: `redis:7-alpine`, `prom/prometheus:v3.10.0`, `grafana/grafana:12.4.0`, `axllent/mailpit:v1.31.6`, `registry:2.8.3`. **`infisical/infisical:latest-postgres` is not pinned.** All are in optional profiles. | community-compose.yml:261, :274, :306, :326, :360, :378 |
| CI actions | Major-version tags (`actions/checkout@v4` etc.), not commit SHAs; workflow token `contents: read` | .github/workflows/ci.yml:26, :54 |

## Signing and provenance

| Item | Today |
|---|---|
| Release tags | **Not signed.** `v1.0-rc10.39` is an annotated tag with no GPG/SSH signature (`git cat-file -p v1.0-rc10.39` shows none). |
| Commits on `main` | Merge commits made through GitHub carry GitHub's web-flow signature (`gpgsig` on the merge commit). Individual contributor commits are not required to be signed. |
| Container images | Not applicable today: built locally (see above). No cosign/Sigstore signing exists. |
| Build provenance (SLSA) | None. |
| Installer checksum | None published; integrity relies on HTTPS to raw.githubusercontent.com and on the tag. |

## SBOM

Before this change the repository produced no SBOM for BOSS itself. (BOSS does show the CVEs and package
names that its scanners recorded for a customer's app — `engine/boss_engine/services/cve_sbom_screen.py`, route
`GET /v1/gap-1257/cve-sbom` in apps/api/app/routers/gap_1257.py:17 — a product feature for
the apps BOSS builds, not BOSS's own bill of materials.)

`scripts/sbom.sh` (added with this pack) writes one:

```bash
scripts/sbom.sh --out ./sbom-out            # the checkout
scripts/sbom.sh --out ./sbom-out --images   # also each local boss-community-*:boss-community image
```

- **With [syft](https://github.com/anchore/syft) on PATH:** CycloneDX JSON of the checkout
  (`boss-source.cdx.json`; test fixtures, examples and templates excluded) and, with `--images`,
  one file per locally built image — the image SBOM is the complete one, since it includes OS
  packages and transitive Python/npm packages.
- **Without syft:** `boss-declared-deps.cdx.json`, a CycloneDX 1.5 file of the declared pins only
  (Python `==` pins, digest-pinned base images, checksummed toolchains, third-party compose
  images). Its metadata says it is not a full SBOM. On `v1.0-rc10.39` it lists 57 components.
- Both modes write `SHA256SUMS` over the files produced. The script installs nothing.

Because images are built on the customer's host, the most accurate SBOM is the one a customer
generates there with `--images` after install.

## Vulnerability scanning of BOSS's own dependencies

- `scripts/deps_audit_strict.py` scores a dependency audit (high/critical fail) for the three
  Python requirement files, with tests in engine/tests/test_deps_audit_strict.py. **It is not run
  in CI** (.github/workflows/ci.yml has no audit step) and there is no Dependabot or Renovate
  configuration in `.github/`.
- The scanners in the image (osv-scanner, Semgrep, ZAP) are for the apps BOSS builds, not run
  against BOSS itself by any release step.

## Gaps (operator decisions or follow-up tickets)

1. Sign release tags (SSH or GPG) and document how to verify them before install.
2. Publish `SHA256SUMS` for `install.sh` / `bootstrap.sh` per release, signed.
3. Run `scripts/sbom.sh` in the release process and attach the output to the GitHub release.
4. Pin `infisical/infisical` to a version, and the optional images and the Postgres base to digests.
5. Pin CI actions to commit SHAs.
6. Add `pip-audit`/osv-scanner on the requirement files and lockfiles to CI, using
   `scripts/deps_audit_strict.py` for the pass/fail rule; add Dependabot or Renovate.
7. Consider `--require-hashes` lockfiles for Python.
8. If a vendor-built image is ever published, sign it (cosign) and attach SBOM and provenance
   attestations.
