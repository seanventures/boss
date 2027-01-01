# Release Supply-Chain Integrity & Verification Guide

> **Not the release path.** The workflow template below is not installed. Releases are signed by
> [.github/workflows/release.yml](../../.github/workflows/release.yml); verify them as
> [docs/security/SUPPLY_CHAIN.md](../security/SUPPLY_CHAIN.md) describes (the cosign identity is
> `release.yml`, not `release-supply-chain.yml`).

This runbook documents how operators, enterprise security reviewers, and auditors
verify BOSS releases end-to-end: signed Git tags, deterministic `SHA256SUMS`
checksums, Cosign / SSH / Ed25519 signatures, CycloneDX 1.5 and SPDX 2.3 SBOMs,
CI action SHA pinning, container digest pinning, and dependency/SAST gates.

For historical baseline context on BOSS's build topology, see
[SBOM_AND_RELEASE_INTEGRITY.md](SBOM_AND_RELEASE_INTEGRITY.md).

---

## 1. Quick Verification Checklist (Before Installing a Release)

Download the release artifacts (`install.sh`, `bootstrap.sh`, `boss-source.cdx.json`,
`boss-source.spdx.json`, `SHA256SUMS`, `SHA256SUMS.sig`, `SHA256SUMS.bundle`) into a
clean directory and verify in this order:

1. **Verify the cryptographic signature on `SHA256SUMS`** (Cosign, SSH, or Ed25519).
2. **Verify file checksums against `SHA256SUMS`** (`sha256sum -c SHA256SUMS`).
3. **Verify the signed Git release tag** (`git tag -v <tag>`).
4. **Inspect the CycloneDX 1.5 and SPDX 2.3 SBOMs** for approved dependencies and hashes.

> Never trust `SHA256SUMS` before verifying its signature first.

---

## 2. Verify Signed Git Release Tags

### SSH-signed tags (recommended for maintainer signing)

Configure the project's `allowed_signers` file and verify the tag before checking it out:

```bash
git config gpg.format ssh
git config gpg.ssh.allowedSignersFile /path/to/boss-allowed-signers

git fetch origin --tags
git tag -v v1.3.0
```

### GPG-signed tags

```bash
gpg --import boss-release-signing-key.asc
git tag -v v1.3.0
```

A valid tag prints `Good "git" signature` (SSH) or `Good signature from ...` (GPG) and exits `0`.
If `git tag -v` exits non-zero or shows no signature block, abort installation.

---

## 3. Verify `SHA256SUMS` Checksums

### Using standard OS utilities

On Linux:

```bash
sha256sum -c SHA256SUMS
```

On macOS:

```bash
shasum -a 256 -c SHA256SUMS
```

### Using BOSS's fail-closed verifier

`scripts/release-supply-chain.sh` rejects modified bytes, missing files, duplicate
entries, path traversal, and (with `--strict-extra`) unexpected unlisted artifacts:

```bash
./scripts/release-supply-chain.sh checksums \
  --verify \
  --strict-extra \
  --manifest ./release-dist/SHA256SUMS \
  --base-dir ./release-dist
```

---

## 4. Verify Cryptographic Signatures

### Option A: Cosign Keyless OIDC (GitHub Actions Releases)

```bash
cosign verify-blob \
  --bundle release-dist/SHA256SUMS.bundle \
  --signature release-dist/SHA256SUMS.sig \
  --certificate-identity-regexp '^https://github\.com/seanventures/boss/\.github/workflows/release-supply-chain\.yml@refs/tags/v.*$' \
  --certificate-oidc-issuer 'https://token.actions.githubusercontent.com' \
  release-dist/SHA256SUMS
```

Verify individual SBOMs the same way:

```bash
cosign verify-blob \
  --bundle release-dist/boss-source.cdx.json.bundle \
  --signature release-dist/boss-source.cdx.json.sig \
  --certificate-identity-regexp '^https://github\.com/seanventures/boss/\.github/workflows/release-supply-chain\.yml@refs/tags/v.*$' \
  --certificate-oidc-issuer 'https://token.actions.githubusercontent.com' \
  release-dist/boss-source.cdx.json
```

### Option B: Cosign Keyed Signing (Air-Gapped / Enterprise HSM)

```bash
cosign verify-blob \
  --key boss-release.pub \
  --signature release-dist/SHA256SUMS.sig \
  release-dist/SHA256SUMS
```

### Option C: SSH Blob Signatures (`ssh-keygen -Y`)

```bash
ssh-keygen -Y verify \
  -f /path/to/boss-allowed-signers \
  -I release@boss.local \
  -n boss-release \
  -s release-dist/SHA256SUMS.sig \
  < release-dist/SHA256SUMS
```

### Option D: Local Deterministic Ed25519 Bundle Signing & Verification

For offline release pipelines and air-gapped verification:

```bash
# Sign a release bundle (generates SHA256SUMS + SHA256SUMS.sig + release-signature-bundle.json)
./scripts/release-supply-chain.sh sign \
  --out ./release-dist \
  --method ed25519 \
  --private-key ./keys/release-ed25519.key.pem \
  --public-key ./keys/release-ed25519.pub.pem \
  ./release-dist/boss-source.cdx.json \
  ./release-dist/boss-source.spdx.json \
  ./release-dist/install.sh

# Verify signature + SHA256SUMS fail-closed against the trusted public key
./scripts/release-supply-chain.sh verify \
  --bundle-dir ./release-dist \
  --method ed25519 \
  --public-key ./keys/release-ed25519.pub.pem \
  --strict-extra
```

---

## 5. Generate and Inspect Dual-Format SBOMs (CycloneDX 1.5 & SPDX 2.3)

### Generate locally

```bash
# Dual CycloneDX 1.5 + SPDX 2.3 SBOMs with PURLs, versions, and manifest SHA-256 hashes
./scripts/release-supply-chain.sh sbom --out ./sbom-out --format both --checksums

# Or via scripts/sbom.sh (uses syft when available, plus SPDX 2.3 with --spdx)
./scripts/sbom.sh --out ./sbom-out --spdx
```

### Inspect CycloneDX 1.5 JSON (`boss-source.cdx.json`)

```bash
# Summary of format, spec version, and total components
jq '{bomFormat, specVersion, serialNumber, component_count: (.components | length)}' \
  sbom-out/boss-source.cdx.json

# List all Python (pypi) and Web (npm) package PURLs
jq -r '.components[] | select(.purl != null) | "\(.type)\t\(.name)\t\(.version)\t\(.purl)"' \
  sbom-out/boss-source.cdx.json | head -n 40

# Inspect manifest file SHA-256 hashes
jq -r '.components[] | select(.type == "file") | "\(.hashes[0].content)  \(.name)"' \
  sbom-out/boss-source.cdx.json
```

### Inspect SPDX 2.3 JSON (`boss-source.spdx.json`)

```bash
# Summary of SPDX document metadata and package/file counts
jq '{spdxVersion, dataLicense, name, packages: (.packages | length), files: (.files | length)}' \
  sbom-out/boss-source.spdx.json

# Extract all package PURLs and SHA-256 checksums
jq -r '.packages[] | select(.externalRefs != null) | "\(.SPDXID)\t\(.name)\t\(.versionInfo)\t\(.externalRefs[0].referenceLocator)"' \
  sbom-out/boss-source.spdx.json | head -n 40
```

---

## 6. Pinning Audits & Dependency / SAST Gates

### Audit GitHub Actions SHA Pinning

Flags every `uses: owner/repo@ref` not pinned to a full 40-character lowercase hex commit SHA:

```bash
# Strictly audit the copy-ready release supply-chain workflow template (must exit 0)
./scripts/release-supply-chain.sh audit-ci \
  docs/maintainers/ci/release-supply-chain.workflow.yaml

# Audit all workflows across the repository
./scripts/release-supply-chain.sh audit-ci .
```

### Audit Container Image Digest Pinning

Flags floating tags (`:latest`, `:latest-postgres`, `:main`, untagged images) and
tag-only references missing `@sha256:<64-hex>` digests across Dockerfiles, Compose
files, and Helm/Kubernetes manifests:

```bash
./scripts/release-supply-chain.sh audit-images Dockerfile.community
./scripts/release-supply-chain.sh audit-images --advisory scripts/install/community-compose.yml
```

### Run Dependency Audit + High-Severity SAST Gate

Wraps `scripts/deps_audit_strict.py` (blocking on `high`/`critical` vulnerabilities)
and runs deterministic Python & JS/TS high-severity SAST checks (hardcoded private keys,
`yaml.load` without `SafeLoader`, `shell=True` with dynamic interpolation, and dynamic
`eval`/`exec`):

```bash
./scripts/release-supply-chain.sh audit-deps-sast \
  --pip-audit-json ./pip-audit.json \
  --npm-audit-json ./pnpm-audit.json \
  --json ./deps-sast-report.json \
  --markdown ./deps-sast-summary.md
```

Exit code is `0` when clean and `1` on any high/critical dependency vulnerability or
high-severity SAST finding.

---

## 7. Enabling the Release Supply-Chain Workflow in GitHub Actions

A copy-ready workflow with 100% SHA-pinned actions is maintained at
[docs/maintainers/ci/release-supply-chain.workflow.yaml](../maintainers/ci/release-supply-chain.workflow.yaml).

To activate it in your fork or enterprise deployment:

```bash
cp docs/maintainers/ci/release-supply-chain.workflow.yaml \
  .github/workflows/release-supply-chain.yml
```
