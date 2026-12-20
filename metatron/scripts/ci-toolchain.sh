#!/usr/bin/env bash
# Install the Rust toolchain pinned in metatron/rust-toolchain.toml (plus optional extra targets)
# on a CI runner. One place to bump the toolchain: rust-toolchain.toml. Used by
# .github/workflows/metatron.yml.
#   usage: ci-toolchain.sh [TARGET...]
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
channel="$(sed -n 's/^channel *= *"\(.*\)"/\1/p' "$here/rust-toolchain.toml")"
[ -n "$channel" ] || { echo "ci-toolchain.sh: no channel in rust-toolchain.toml" >&2; exit 1; }
if ! command -v rustup >/dev/null 2>&1; then
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain none
  echo "$HOME/.cargo/bin" >> "${GITHUB_PATH:-/dev/null}"
  export PATH="$HOME/.cargo/bin:$PATH"
fi
rustup toolchain install "$channel" --profile minimal --component clippy,rustfmt --no-self-update
for t in "$@"; do rustup target add --toolchain "$channel" "$t"; done
cd "$here" && rustc --version && cargo --version
