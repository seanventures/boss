# Metatron Release Engineering & Python TUI Retirement (`MT-11`)

Status: done (`BOSSAPP-1382`). Signed release binaries are published on every `v*` tag, the installers download and verify them, and the Python TUI is deleted. The Rust `metatron` is the only BOSS CLI.

## 1. Retirement

| Step | State | `boss metatron` behaviour |
|---|---|---|
| Step 2 (side-by-side) | Rust binary optional | `--rust` launched the Rust binary; default fell back to Python |
| Step 4 (Rust default) | Rust binary installed by installer / `boss upgrade` | Rust by default; `--legacy` kept the Python TUI |
| Step 5 (retirement) | **Done** | Rust only. Deleted: `scripts/metatron_tui.py`, `scripts/metatron_render.py`, `scripts/metatron_shell.py`, `scripts/metatron-requirements.txt`, `engine/boss_engine/cli/metatron.py`, the `metatron_python()` venv bootstrap and `--legacy` in `scripts/install/boss.sh`, the Python TUI's tests and snapshots, `metatron/scripts/parity-check.py`, and Rich/prompt_toolkit from the API image. `make metatron` runs `boss metatron`. `--rust` is still accepted as a no-op |

The server-side Metatron API (`/v1/metatron/*`) is unchanged. `scripts/export_community_openapi.py` (the Community contract) now carries its own schema resolver and takes operation IDs from `boss_engine.services.api_operation_ids`; its tests moved to `scripts/tests/test_community_openapi_contract.py`.

## 2. Release targets and packaging

Targets (`.github/workflows/metatron.yml`, `metatron/deny.toml`):
- `darwin-arm64` (`aarch64-apple-darwin`)
- `darwin-x86_64` (`x86_64-apple-darwin`)
- `linux-x86_64` (`x86_64-unknown-linux-musl`)
- `linux-arm64` (`aarch64-unknown-linux-musl`)

Scripts under `metatron/scripts/`:
- `package-release.sh`: `metatron-<version>-<os>-<arch>.tar.gz` with `metatron`, `LICENSE`, `THIRD-PARTY-NOTICES.md`, `THIRD-PARTY`; appends its SHA-256 to `SHA256SUMS`.
- `verify-release.sh`: SHA-256 against `SHA256SUMS` (fails closed on a mismatch or a missing entry), then the GitHub artifact attestation with `gh attestation verify --repo seanventures/boss` (`--attestation auto|require|skip`; auto checks when `gh` is installed and signed in, otherwise says so).
- `install-metatron.sh`: zero-Python installer. Default source `https://github.com/seanventures/boss/releases/latest/download`; `--tag` / `BOSS_METATRON_TAG`, `--base-url` / `BOSS_METATRON_RELEASE_URL`, `--from-dir` / `BOSS_METATRON_RELEASE_DIR` override it; `BOSS_METATRON_REPO` names another repository. Nothing is installed unless verification passes.
- `render-homebrew-formula.sh`: `Formula/metatron.rb` from a version and `SHA256SUMS`.

## 3. Signing: GitHub artifact attestations

Decision: Sigstore keyless build provenance via `actions/attest-build-provenance` (pinned by commit SHA). No signing key or secret exists to manage or leak; the job's OIDC token is the identity, and the attestation is stored on the repository and in the public Sigstore transparency log.

Pipeline (`.github/workflows/metatron.yml`):

| Job | Runs on | Permissions (job level) | Does |
|---|---|---|---|
| `build` x4, `bundle` | PRs, main, tags, dispatch | `contents: read` (workflow default) | builds, packages, one `SHA256SUMS`, verifies and installs from the bundle |
| `attest` | `v*` tag push, `workflow_dispatch` | `contents: read`, `id-token: write`, `attestations: write` | attests every archive and `SHA256SUMS`, then verifies them with `verify-release.sh --attestation require` and installs with the attestation required |
| `publish` | `v*` tag push only | `contents: write` | attaches the archives and `SHA256SUMS` to the tag's GitHub release (waits up to 20 min for the release, then creates it) |

A `workflow_dispatch` run is the dry run: it attests and verifies, and uploads nothing. (A dispatch needs the workflow on the default branch.)

Verify by hand:

```sh
sha256sum -c SHA256SUMS --ignore-missing          # macOS: shasum -a 256 -c SHA256SUMS --ignore-missing
gh attestation verify metatron-<version>-<os>-<arch>.tar.gz --repo seanventures/boss
gh attestation verify SHA256SUMS --repo seanventures/boss
```

## 4. Tests

- `scripts/tests/test_metatron_release_plumbing.py`: packaging and checksum; the installer refuses a checksum mismatch (local bundle and download); default release URL, `--tag` and `BOSS_METATRON_RELEASE_URL`; attestation verified with `gh`, refused when `gh attestation verify` fails, refused when required without `gh` or without a sign-in, a clear note in auto mode; `boss metatron` with no Python on the machine; `boss upgrade` installs the verified binary; the workflow's least-privilege permissions and SHA-pinned attest action.
- The `attest` job itself is the end-to-end check of the real attestation path.
