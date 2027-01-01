# SBOMs, signed releases and how to verify them

What a BOSS release ships to prove where it came from, and the commands to check it before you
install. The workflow is [.github/workflows/release.yml](../../.github/workflows/release.yml); the
scripts it runs are in [scripts/release/](../../scripts/release/), and you run the same verifier.

## What each release carries

On a `v*` tag the release workflow builds, signs and attaches these files to the tag's GitHub
release:

| File | What it is |
|---|---|
| `boss-image-<name>.cdx.json` | CycloneDX 1.6 SBOM of each image the installer builds (`api`, `worker`, `web`, `egress`, `mcp-tools`, `runner`, `db`), OS packages included, made by syft from the image built in CI from the tagged commit |
| `boss-image-<name>.json` | What was built: Dockerfile, target, the compose services that use it, the build args, the source commit, and the image ID |
| `boss-package-<name>.cdx.json` | CycloneDX 1.6 SBOM of each shipped package directory (`engine`, `apps/*`, `packages/*`, `services/*`, `metatron`). pnpm workspace members are resolved from the root `pnpm-lock.yaml` ([scripts/release/pnpm_sbom.py](../../scripts/release/pnpm_sbom.py)); dev dependencies have scope `excluded` |
| `boss-source.cdx.json` | CycloneDX 1.6 SBOM of the whole source tree, lockfiles included (tests, examples, templates and docs excluded) |
| `boss-<version>-source.tar.gz` | `git archive` of the tagged commit |
| `boss-<chart version>.tgz` | The Helm chart, `helm package deploy/helm/boss` |
| `install.sh`, `bootstrap.sh` | The installer scripts at the tag |
| `SHA256SUMS` | SHA-256 of every file above |
| `SHA256SUMS.sigstore.json` | cosign keyless signature bundle for `SHA256SUMS` |

In addition, every file has a GitHub build-provenance attestation (Sigstore keyless), the same
mechanism Metatron's binaries use ([.github/workflows/metatron.yml](../../.github/workflows/metatron.yml)).
Metatron's archives and their own `SHA256SUMS` are attached by that workflow.

Each image is built with the compose build args at the installer's defaults. The web bundle compiles in its API address, so the CI-built web image carries the default (`http://127.0.0.1:8000`) where yours carries your install's; its components are the same.

Which images and packages get an SBOM is not a hand-kept list.
[scripts/release/release_plan.py](../../scripts/release/release_plan.py) reads every `build:`
in [scripts/install/community-compose.yml](../../scripts/install/community-compose.yml) and every
package directory with a dependency manifest, and the workflow's matrix is that output. The
bundle job fails if any planned SBOM is missing, and
[scripts/tests/test_release_supply_chain.py](../../scripts/tests/test_release_supply_chain.py)
fails if a compose build or a package directory is missing from the plan.

## How signing works

- **No keys, no secrets.** The `attest` job signs with its GitHub OIDC token: Sigstore's Fulcio
  issues a short-lived certificate naming the workflow, and the signature is recorded in the public
  Rekor transparency log. The certificate identity is
  `https://github.com/seanventures/boss/.github/workflows/release.yml@refs/tags/v<version>`, issued
  by `https://token.actions.githubusercontent.com`.
- **Least privilege.** The workflow token is `contents: read`. Only `attest` gets `id-token:
  write` and `attestations: write`; only `publish` gets `contents: write`; only
  `publish-images` gets `packages: write`. Every action is pinned to a commit SHA.
- **Pinned tools.** syft and cosign are downloaded at fixed versions and checked against their
  published SHA-256 before they run ([scripts/release/install-tools.sh](../../scripts/release/install-tools.sh)).
- **Verified before upload.** The `attest` job verifies the cosign signature and every
  attestation with the same [verify-release.sh](../../scripts/release/verify-release.sh) you run.
  `publish` runs only after that and after the version guard (the tag must be `v` + `VERSION`).
- **Dry run.** A `workflow_dispatch` run builds, signs, attests and verifies, then stops: nothing
  is uploaded. A pull request that changes the workflow or `scripts/release/` runs everything up
  to the bundle, plus a full image-signing rehearsal per image (below), without signing anything
  publicly.

## Verify a release before installing

Download every asset of the release into an empty directory, then:

```bash
git clone --depth 1 --branch v1.5.5 https://github.com/seanventures/boss boss-src
boss-src/scripts/release/verify-release.sh --dir ./boss-v1.5.5 --strict
```

It checks the signature on `SHA256SUMS` (cosign if installed, otherwise `gh attestation verify`;
with neither it refuses), then every listed file's SHA-256, and with `--strict` refuses any file in
the directory that `SHA256SUMS` doesn't list. It exits non-zero on any failure.

The same checks by hand:

```bash
cosign verify-blob \
  --bundle SHA256SUMS.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/seanventures/boss/\.github/workflows/release\.yml@refs/tags/v.+$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  SHA256SUMS
sha256sum -c SHA256SUMS            # macOS: shasum -a 256 -c SHA256SUMS

# or, per file, with the GitHub CLI
gh attestation verify boss-1.5.5-source.tar.gz --repo seanventures/boss \
  --signer-workflow seanventures/boss/.github/workflows/release.yml
```

Inspect an SBOM:

```bash
jq '{specVersion, component: .metadata.component.name, n: (.components | length)}' boss-image-api.cdx.json
jq -r '.components[] | "\(.name)\t\(.version)\t\(.purl // "")"' boss-image-api.cdx.json | head
```

## Container images

**How an install gets its images today.** The installer builds every BOSS image on your host from
the tagged source ([install.sh](../../install.sh), compose `build:` entries). No BOSS image is
pulled from a registry, so there is no vendor image to verify on that path. What you can verify is
the source (the signed source archive, or the tag) and what the image contains: the release's
`boss-image-<name>.cdx.json` is the SBOM of the same Dockerfile and target built from the same
commit in CI. Your local build resolves base-image digests and checksummed toolchains identically,
but apt/pip layers can pick up newer patch versions, so run
[scripts/sbom.sh](../../scripts/sbom.sh) `--images` on your host for the exact SBOM of what you
run.

**Published, signed images.** The `publish-images` job pushes each image to
`ghcr.io/<owner>/boss-community-<name>:<version>`, signs it by digest with cosign keyless, and
attaches its CycloneDX SBOM as a signed attestation
([scripts/release/sign-image.sh](../../scripts/release/sign-image.sh)). It runs only on a tag
push and only when the repository variable `BOSS_PUBLISH_IMAGES` is `true`. That variable is not
set, so **no image is published today**. When it is, verify an image by digest:

```bash
scripts/release/verify-release.sh --image ghcr.io/seanventures/boss-community-api@sha256:<digest>

# by hand
cosign verify ghcr.io/seanventures/boss-community-api@sha256:<digest> \
  --certificate-identity-regexp '^https://github\.com/seanventures/boss/\.github/workflows/release\.yml@refs/tags/v.+$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
cosign verify-attestation --type cyclonedx ghcr.io/seanventures/boss-community-api@sha256:<digest> \
  --certificate-identity-regexp '^https://github\.com/seanventures/boss/\.github/workflows/release\.yml@refs/tags/v.+$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Always verify and deploy by digest: a tag can be moved.

**The rehearsal.** Off a tag, each `images` job pushes its image to a registry that exists only
inside that job, signs it by digest with an ephemeral cosign key (no transparency-log upload),
attaches the SBOM attestation and verifies both through `verify-release.sh --image`. The keyless
path on a tag differs only in where the certificate comes from.

## Run it yourself

```bash
scripts/release/install-tools.sh --bin-dir /tmp/boss-tools            # syft + cosign, checksum verified
export PATH=/tmp/boss-tools:$PATH
scripts/release/sbom.sh --out ./sbom --version "$(cat VERSION)" source
scripts/release/sbom.sh --out ./sbom --version "$(cat VERSION)" packages
scripts/release/sbom.sh --out ./sbom --version "$(cat VERSION)" image api boss-community-api:boss-community
```

## Older pages

[docs/enterprise/SBOM_AND_RELEASE_INTEGRITY.md](../enterprise/SBOM_AND_RELEASE_INTEGRITY.md)
describes the state before this workflow (no release SBOMs, no signatures).
[docs/enterprise/SUPPLY_CHAIN_INTEGRITY.md](../enterprise/SUPPLY_CHAIN_INTEGRITY.md) documents an
uninstalled workflow template and the `scripts/release-supply-chain.sh` helpers; its cosign
identity (`release-supply-chain.yml`) is not the one releases are signed with. This page is the
current one. Remaining gaps are in [GAPS.md](GAPS.md).
