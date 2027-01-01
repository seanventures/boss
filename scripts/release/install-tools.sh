#!/usr/bin/env bash
# Install the release supply-chain tools at pinned versions, each checked against its published
# SHA-256 before it is unpacked or run. One place to bump them (the release workflow and local
# dry runs both call this).
#
#   install-tools.sh --bin-dir DIR [syft] [cosign]      (both when none is named)
#
# syft writes the CycloneDX SBOMs; cosign signs and verifies (Sigstore keyless in CI).
set -euo pipefail

SYFT_VERSION=1.57.2
COSIGN_VERSION=2.6.6
# From each release's checksums file (syft_<v>_checksums.txt, cosign_checksums.txt).
SYFT_SHA256_linux_amd64=ad92bd3ec1b94a3df01d4d0aec199afa9c42b72e86da436ff5f837914d32706b
SYFT_SHA256_linux_arm64=8efe605309c98798e1ee0cffdcf8c05ca26819b4cd44c0b03650f1e963e9bdb6
SYFT_SHA256_darwin_arm64=38afbcc03a9d9afac2d7572432fd2c435e051e03930582ea90f4710ffb515224
COSIGN_SHA256_linux_amd64=5fa3aa8eb78b8bdb29f129ee080a7581b411fa2240e270174f8b0ce18ef78905
COSIGN_SHA256_linux_arm64=542d347f063b024a68bdf6f84927f5093b9684c843021a04b0ecdf2fef9e39d7
COSIGN_SHA256_darwin_arm64=0f2d189dcedbd5da8025072ab7ba27d76687164bf5f60ea3601050cc173363e4

BIN_DIR=""
TOOLS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin-dir) BIN_DIR="${2:?--bin-dir needs a path}"; shift 2 ;;
    syft|cosign) TOOLS+=("$1"); shift ;;
    -h|--help) sed -n 2,9p "$0"; exit 0 ;;
    *) echo "install-tools.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$BIN_DIR" ]] || { echo "install-tools.sh: --bin-dir is required" >&2; exit 2; }
[[ ${#TOOLS[@]} -gt 0 ]] || TOOLS=(syft cosign)
mkdir -p "$BIN_DIR"

case "$(uname -s)" in Linux) os=linux ;; Darwin) os=darwin ;; *) echo "install-tools.sh: unsupported OS" >&2; exit 2 ;; esac
case "$(uname -m)" in x86_64|amd64) arch=amd64 ;; arm64|aarch64) arch=arm64 ;; *) echo "install-tools.sh: unsupported arch" >&2; exit 2 ;; esac

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'; else shasum -a 256 "$1" | awk '{print $1}'; fi
}

fetch_checked() {  # url expected_sha dest
  local url="$1" want="$2" dest="$3" got
  case "$want" in ''|__*) echo "install-tools.sh: no pinned checksum for ${os}/${arch}: $url" >&2; exit 2 ;; esac
  curl -fsSL --proto '=https' --tlsv1.2 -o "$dest" "$url"
  got="$(sha256_of "$dest")"
  if [[ "$got" != "$want" ]]; then
    echo "install-tools.sh: SHA-256 mismatch for $url" >&2
    rm -f "$dest"; exit 1
  fi
}

tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
for tool in "${TOOLS[@]}"; do
  case "$tool" in
    syft)
      var="SYFT_SHA256_${os}_${arch}"
      f="syft_${SYFT_VERSION}_${os}_${arch}.tar.gz"
      fetch_checked "https://github.com/anchore/syft/releases/download/v${SYFT_VERSION}/$f" "${!var}" "$tmp/$f"
      tar -xzf "$tmp/$f" -C "$tmp" syft
      install -m 0755 "$tmp/syft" "$BIN_DIR/syft"
      "$BIN_DIR/syft" version | awk '/^Version:/ {print "syft " $2}'
      ;;
    cosign)
      var="COSIGN_SHA256_${os}_${arch}"
      f="cosign-${os}-${arch}"
      fetch_checked "https://github.com/sigstore/cosign/releases/download/v${COSIGN_VERSION}/$f" "${!var}" "$tmp/$f"
      install -m 0755 "$tmp/$f" "$BIN_DIR/cosign"
      "$BIN_DIR/cosign" version 2>/dev/null | awk '/^GitVersion:/ {print "cosign " $2}'
      ;;
  esac
done
