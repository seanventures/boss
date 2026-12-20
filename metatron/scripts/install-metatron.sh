#!/usr/bin/env bash
# Zero-Python installer for the native Rust Metatron CLI binary (`MT-11`).
# Detects OS/arch, downloads (or copies) the per-OS archive and SHA256SUMS, refuses an archive
# whose SHA-256 does not match, verifies its GitHub artifact attestation with `gh` when gh is
# available (verify-release.sh), and installs atomically into --bin-dir.
#
# Where it downloads from, first match wins:
#   --from-dir DIR / BOSS_METATRON_RELEASE_DIR   a local release bundle (no attestation check
#                                                 unless --attestation is given)
#   --base-url URL / BOSS_METATRON_RELEASE_URL   a mirror holding the archives and SHA256SUMS
#   --tag TAG / BOSS_METATRON_TAG                https://github.com/<repo>/releases/download/TAG
#   (default)                                    https://github.com/<repo>/releases/latest/download
# <repo> is BOSS_METATRON_REPO (default seanventures/boss).
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: install-metatron.sh [--bin-dir DIR] [--version SEMVER]
                           [--from-dir LOCAL_RELEASE_DIR | --base-url URL | --tag TAG]
                           [--attestation auto|require|skip] [--pubkey MINISIGN_PUBKEY]
With no source, downloads the latest release from https://github.com/seanventures/boss/releases.
EOF
}

BIN_DIR="${BOSS_METATRON_BIN_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/boss/bin}"
VERSION="${BOSS_METATRON_VERSION:-}"
FROM_DIR="${BOSS_METATRON_RELEASE_DIR:-}"
BASE_URL="${BOSS_METATRON_RELEASE_URL:-}"
PUBKEY="${BOSS_METATRON_PUBKEY:-}"
REPO="${BOSS_METATRON_REPO:-seanventures/boss}"
TAG="${BOSS_METATRON_TAG:-}"
ATTESTATION="${BOSS_METATRON_ATTESTATION:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin-dir) BIN_DIR="${2:?--bin-dir needs dir}"; shift 2 ;;
    --version) VERSION="${2:?--version needs version}"; shift 2 ;;
    --from-dir) FROM_DIR="${2:?--from-dir needs dir}"; shift 2 ;;
    --base-url) BASE_URL="${2:?--base-url needs url}"; shift 2 ;;
    --pubkey) PUBKEY="${2:?--pubkey needs key}"; shift 2 ;;
    --tag) TAG="${2:?--tag needs a release tag}"; shift 2 ;;
    --attestation) ATTESTATION="${2:?--attestation needs auto|require|skip}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "install-metatron.sh: unknown option: $1" >&2; exit 2 ;;
  esac
done

detect_os() {
  case "$(uname -s)" in
    Darwin) echo darwin ;;
    Linux) echo linux ;;
    *) echo "unsupported OS: $(uname -s)" >&2; exit 2 ;;
  esac
}

detect_arch() {
  case "$(uname -m)" in
    arm64|aarch64) echo arm64 ;;
    x86_64|amd64) echo x86_64 ;;
    *) echo "unsupported architecture: $(uname -m)" >&2; exit 2 ;;
  esac
}

OS="$(detect_os)"
ARCH="$(detect_arch)"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERIFY_SCRIPT="$SCRIPT_DIR/verify-release.sh"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

if [[ -z "$FROM_DIR" && -z "$BASE_URL" ]]; then
  if [[ -n "$TAG" ]]; then
    BASE_URL="https://github.com/${REPO}/releases/download/${TAG}"
  else
    BASE_URL="https://github.com/${REPO}/releases/latest/download"
  fi
fi
# A downloaded archive has its attestation checked when gh can; a local bundle (a build on this
# machine, a CI artifact) is checksum-only unless the caller asks.
if [[ -z "$ATTESTATION" ]]; then
  if [[ -n "$FROM_DIR" ]]; then ATTESTATION=skip; else ATTESTATION=auto; fi
fi

if [[ -n "$FROM_DIR" ]]; then
  [[ -f "$FROM_DIR/SHA256SUMS" ]] || { echo "install-metatron.sh: missing SHA256SUMS in $FROM_DIR" >&2; exit 1; }
  cp "$FROM_DIR/SHA256SUMS" "$TMP_DIR/SHA256SUMS"
  [[ -f "$FROM_DIR/SHA256SUMS.minisig" ]] && cp "$FROM_DIR/SHA256SUMS.minisig" "$TMP_DIR/SHA256SUMS.minisig"
  if [[ -n "$VERSION" ]]; then
    ARTIFACT="metatron-${VERSION}-${OS}-${ARCH}.tar.gz"
  else
    ARTIFACT="$(awk -v pat="-${OS}-${ARCH}\\.tar\\.gz\$" '$2 ~ pat { print $2; exit }' "$TMP_DIR/SHA256SUMS")"
  fi
  [[ -n "$ARTIFACT" && -f "$FROM_DIR/$ARTIFACT" ]] || {
    echo "install-metatron.sh: no release archive for ${OS}-${ARCH} in $FROM_DIR" >&2; exit 1;
  }
  cp "$FROM_DIR/$ARTIFACT" "$TMP_DIR/$ARTIFACT"
elif [[ -n "$BASE_URL" ]]; then
  command -v curl >/dev/null 2>&1 || { echo "install-metatron.sh: curl is required to download the release" >&2; exit 1; }
  BASE="${BASE_URL%/}"
  printf 'Downloading Metatron for %s-%s from %s\n' "$OS" "$ARCH" "$BASE" >&2
  curl -fsSL "$BASE/SHA256SUMS" -o "$TMP_DIR/SHA256SUMS" ||
    { echo "install-metatron.sh: could not download $BASE/SHA256SUMS" >&2; exit 1; }
  if [[ -n "$PUBKEY" ]]; then
    curl -fsSL "$BASE/SHA256SUMS.minisig" -o "$TMP_DIR/SHA256SUMS.minisig"
  fi
  if [[ -n "$VERSION" ]]; then
    ARTIFACT="metatron-${VERSION}-${OS}-${ARCH}.tar.gz"
  else
    ARTIFACT="$(awk -v pat="-${OS}-${ARCH}\\.tar\\.gz\$" '$2 ~ pat { print $2; exit }' "$TMP_DIR/SHA256SUMS")"
  fi
  [[ -n "$ARTIFACT" ]] || { echo "install-metatron.sh: no release archive for ${OS}-${ARCH} in SHA256SUMS" >&2; exit 1; }
  curl -fsSL "$BASE/$ARTIFACT" -o "$TMP_DIR/$ARTIFACT" ||
    { echo "install-metatron.sh: could not download $BASE/$ARTIFACT" >&2; exit 1; }
fi

VERIFY_ARGS=(--archive "$TMP_DIR/$ARTIFACT" --checksums "$TMP_DIR/SHA256SUMS"
             --attestation "$ATTESTATION" --attest-repo "$REPO")
if [[ -n "$PUBKEY" ]]; then
  VERIFY_ARGS+=(--sig "$TMP_DIR/SHA256SUMS.minisig" --pubkey "$PUBKEY")
fi
bash "$VERIFY_SCRIPT" "${VERIFY_ARGS[@]}" >/dev/null ||
  { echo "install-metatron.sh: refusing $ARTIFACT: it failed verification (nothing installed)" >&2; exit 1; }

tar -C "$TMP_DIR" -xzf "$TMP_DIR/$ARTIFACT"
BIN_FOUND="$(find "$TMP_DIR" -maxdepth 2 -type f -name metatron | head -n 1)"
[[ -n "$BIN_FOUND" ]] || { echo "install-metatron.sh: archive $ARTIFACT did not contain a metatron binary" >&2; exit 1; }

mkdir -p "$BIN_DIR"
DEST="$BIN_DIR/metatron"
cp "$BIN_FOUND" "${DEST}.new.$$"
chmod 0755 "${DEST}.new.$$"
mv -f "${DEST}.new.$$" "$DEST"

printf 'Installed verified metatron (%s-%s) to %s\n' "$OS" "$ARCH" "$DEST"
