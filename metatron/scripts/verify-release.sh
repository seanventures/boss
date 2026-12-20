#!/usr/bin/env bash
# Verify a Metatron release tarball (`MT-11`): its SHA-256 against SHA256SUMS, and its GitHub
# artifact attestation (Sigstore keyless build provenance) with `gh attestation verify`.
# Fails closed on a missing entry, a checksum mismatch, or an attestation that does not verify.
#
#   --attestation auto     verify when `gh` is installed and signed in; otherwise say so and
#                          rely on the checksum (the default)
#   --attestation require  refuse unless the attestation verifies
#   --attestation skip     checksum only (a local build has no attestation)
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: verify-release.sh --archive PATH --checksums PATH
                         [--attestation auto|require|skip] [--attest-repo OWNER/REPO]
                         [--sig PATH --pubkey KEY_OR_PATH]
EOF
}

ARCHIVE=""
CHECKSUMS=""
SIG_FILE=""
PUBKEY=""
ATTESTATION="${BOSS_METATRON_ATTESTATION:-auto}"
ATTEST_REPO="${BOSS_METATRON_REPO:-seanventures/boss}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --archive) ARCHIVE="${2:?--archive needs path}"; shift 2 ;;
    --checksums) CHECKSUMS="${2:?--checksums needs path}"; shift 2 ;;
    --sig) SIG_FILE="${2:?--sig needs path}"; shift 2 ;;
    --pubkey) PUBKEY="${2:?--pubkey needs key}"; shift 2 ;;
    --attestation) ATTESTATION="${2:?--attestation needs auto|require|skip}"; shift 2 ;;
    --attest-repo) ATTEST_REPO="${2:?--attest-repo needs OWNER/REPO}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "verify-release.sh: unknown option: $1" >&2; exit 2 ;;
  esac
done

case "$ATTESTATION" in
  auto|require|skip) ;;
  *) echo "verify-release.sh: --attestation must be auto, require or skip (got $ATTESTATION)" >&2; exit 2 ;;
esac

[[ -f "$ARCHIVE" ]] || { echo "verify-release.sh: archive not found: $ARCHIVE" >&2; exit 2; }
[[ -f "$CHECKSUMS" ]] || { echo "verify-release.sh: checksums not found: $CHECKSUMS" >&2; exit 2; }

if [[ -n "$SIG_FILE" || -n "$PUBKEY" ]]; then
  [[ -f "$SIG_FILE" && -n "$PUBKEY" ]] || { echo "verify-release.sh: both --sig and --pubkey are required for signature verification" >&2; exit 2; }
  command -v minisign >/dev/null 2>&1 || { echo "verify-release.sh: minisign is required to verify $SIG_FILE" >&2; exit 2; }
  if [[ -f "$PUBKEY" ]]; then
    minisign -Vm "$CHECKSUMS" -x "$SIG_FILE" -p "$PUBKEY" >/dev/null
  else
    minisign -Vm "$CHECKSUMS" -x "$SIG_FILE" -P "$PUBKEY" >/dev/null
  fi
fi

NAME="$(basename "$ARCHIVE")"
EXPECTED="$(awk -v target="$NAME" '$2 == target { print $1; exit }' "$CHECKSUMS")"
[[ -n "$EXPECTED" ]] || { echo "verify-release.sh: no checksum entry for $NAME in $CHECKSUMS" >&2; exit 1; }

if command -v sha256sum >/dev/null 2>&1; then
  ACTUAL="$(sha256sum "$ARCHIVE" | awk '{print $1}')"
else
  ACTUAL="$(shasum -a 256 "$ARCHIVE" | awk '{print $1}')"
fi

if [[ "$ACTUAL" != "$EXPECTED" ]]; then
  echo "verify-release.sh: SHA-256 mismatch for $NAME (expected $EXPECTED, got $ACTUAL)" >&2
  exit 1
fi

# The checksum only proves the archive matches SHA256SUMS, which came from the same place. The
# attestation proves both were built by this repository's release workflow.
verify_attestation() {
  local how="--attestation require" err
  if [[ "$ATTESTATION" == skip ]]; then
    return 0
  fi
  if ! command -v gh >/dev/null 2>&1; then
    if [[ "$ATTESTATION" == require ]]; then
      echo "verify-release.sh: $how needs the GitHub CLI (gh) to check $NAME's build provenance; install gh from https://cli.github.com" >&2
      exit 1
    fi
    printf 'note: GitHub CLI (gh) not found, so the build attestation of %s was not checked (SHA-256 only).\n      Install gh and run: gh attestation verify %s --repo %s\n' "$NAME" "$NAME" "$ATTEST_REPO" >&2
    return 0
  fi
  if [[ -z "${GH_TOKEN:-}${GITHUB_TOKEN:-}" ]] && ! gh auth status >/dev/null 2>&1; then
    if [[ "$ATTESTATION" == require ]]; then
      echo "verify-release.sh: $how needs gh to be signed in (gh auth login) to check $NAME's build provenance" >&2
      exit 1
    fi
    printf 'note: gh is not signed in, so the build attestation of %s was not checked (SHA-256 only).\n      Run gh auth login, then: gh attestation verify %s --repo %s\n' "$NAME" "$NAME" "$ATTEST_REPO" >&2
    return 0
  fi
  if ! err="$(gh attestation verify "$ARCHIVE" --repo "$ATTEST_REPO" 2>&1 >/dev/null)"; then
    printf 'verify-release.sh: build attestation of %s did NOT verify for %s; refusing it.\n%s\n' "$NAME" "$ATTEST_REPO" "$(printf '%s' "$err" | tail -n 3)" >&2
    exit 1
  fi
  ATTESTED=" (attestation verified: $ATTEST_REPO)"
}

ATTESTED=""
verify_attestation

printf 'OK %s %s%s\n' "$NAME" "$ACTUAL" "$ATTESTED"
