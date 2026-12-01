#!/usr/bin/env bash
# A software bill of materials for a BOSS checkout or release (BOSSAPP-1525).
#
#   scripts/sbom.sh [--out DIR] [--images] [--tag TAG] [--spdx]
#
# With syft on PATH (https://github.com/anchore/syft), writes CycloneDX JSON:
#   DIR/boss-source.cdx.json           the checkout: Python pins, pnpm/npm lockfiles, go.sum
#   DIR/boss-community-<svc>.cdx.json  with --images: each locally built image boss-community-*:TAG
#                                      (TAG defaults to boss-community, the installer's tag)
# With --spdx, also writes DIR/boss-source.spdx.json (SPDX 2.3 JSON) via
# scripts/release_supply_chain.py and includes it in DIR/SHA256SUMS.
# Without syft, writes DIR/boss-declared-deps.cdx.json instead: a CycloneDX file of the DECLARED
# pins only (requirements files, base-image digests, checksummed toolchains, third-party compose
# images). It is not a full SBOM: transitive Python and npm packages are not listed. Install syft
# yourself (for example in ~/.local/bin) for the full one; this script installs nothing.
#
# Always writes DIR/SHA256SUMS over the files it produced. DIR defaults to ./sbom-out.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
out="$root/sbom-out"
images=0
spdx=0
tag="boss-community"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) out="${2:?--out needs a directory}"; shift 2 ;;
    --images) images=1; shift ;;
    --spdx) spdx=1; shift ;;
    --tag) tag="${2:?--tag needs a value}"; shift 2 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "sbom.sh: unknown argument $1" >&2; exit 2 ;;
  esac
done
mkdir -p "$out"
version="$(git -C "$root" describe --tags --always 2>/dev/null || echo unknown)"
produced=()

if command -v syft >/dev/null 2>&1; then
  # Test fixtures, examples and templates are sample apps, not part of what BOSS ships.
  syft "dir:$root" -q --source-name boss --source-version "$version" \
    --exclude './**/node_modules/**' --exclude './engine/tests/**' --exclude './apps/api/tests/**' \
    --exclude './examples/**' --exclude './templates/**' --exclude './sbom-out/**' \
    -o "cyclonedx-json=$out/boss-source.cdx.json"
  produced+=("boss-source.cdx.json")
  if [[ $images -eq 1 ]]; then
    if ! command -v docker >/dev/null 2>&1; then
      echo "sbom.sh: --images needs docker; image SBOMs skipped." >&2
    else
      matched=0
      while read -r ref; do
        [[ -n "$ref" ]] || continue
        name="${ref%%:*}"
        syft "docker:$ref" -q -o "cyclonedx-json=$out/$name.cdx.json"
        produced+=("$name.cdx.json"); matched=$((matched + 1))
      done < <(docker image ls --format '{{.Repository}}:{{.Tag}}' | grep -E "^boss-community-[a-z-]+:${tag}\$" | sort -u || true)
      [[ $matched -gt 0 ]] || echo "sbom.sh: no local image matches boss-community-*:${tag}; image SBOMs skipped." >&2
    fi
  fi
else
  echo "sbom.sh: syft is not on PATH; writing the declared pins only (not a full SBOM)." >&2
  [[ $images -eq 1 ]] && echo "sbom.sh: --images needs syft; skipped." >&2
  command -v python3 >/dev/null 2>&1 || { echo "sbom.sh: without syft this needs python3; install syft or python3." >&2; exit 1; }
  python3 - "$root" "$version" "$out/boss-declared-deps.cdx.json" <<'PY'
import json, re, sys, uuid, datetime, pathlib
root, version, dest = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
comps, seen = [], set()
def add(c):
    if c["bom-ref"] not in seen:
        seen.add(c["bom-ref"]); comps.append(c)
for req in ("engine/requirements.txt", "apps/api/requirements.txt", "apps/worker/requirements.txt",
            "apps/api/requirements-observability.txt", "apps/egress/requirements.txt",
            "apps/runner/requirements.txt", "scripts/metatron-requirements.txt"):
    p = root / req
    if not p.exists():
        continue
    for line in p.read_text().splitlines():
        m = re.match(r"\s*([A-Za-z0-9_.\-\[\]]+)\s*==\s*([^\s;#]+)", line)
        if m:
            name = re.sub(r"\[.*\]", "", m.group(1)).lower()
            add({"type": "library", "name": name, "version": m.group(2),
                 "purl": f"pkg:pypi/{name}@{m.group(2)}", "bom-ref": f"pkg:pypi/{name}@{m.group(2)}",
                 "properties": [{"name": "boss:declared-in", "value": req}]})
docker = (root / "Dockerfile.community").read_text()
for img in sorted(set(re.findall(r"(?:FROM|--from=)\s*([a-z0-9./_-]+:[^\s@]+@sha256:[0-9a-f]{64})", docker))):
    name, digest = img.split("@")
    add({"type": "container", "name": name.split(":")[0], "version": name.split(":")[1],
         "hashes": [{"alg": "SHA-256", "content": digest.split(":")[1]}], "bom-ref": img,
         "properties": [{"name": "boss:declared-in", "value": "Dockerfile.community"}]})
args = dict(re.findall(r"^ARG ([A-Z0-9_]+)=(\S+)", docker, re.M))
for tool in ("JDK", "MAVEN", "GRADLE", "SEMGREP", "OSV_SCANNER", "ZAP", "GO"):
    v = args.get(f"{tool}_VERSION")
    if v:
        hashes = [{"alg": "SHA-512" if k.endswith("SHA512") else "SHA-256", "content": val}
                  for k, val in args.items() if k.startswith(tool + "_SHA")]
        add({"type": "application", "name": tool.lower().replace("_", "-"), "version": v,
             "hashes": hashes, "bom-ref": f"toolchain:{tool.lower()}@{v}",
             "properties": [{"name": "boss:declared-in", "value": "Dockerfile.community"}]})
compose = (root / "scripts/install/community-compose.yml").read_text()
for img in sorted(set(re.findall(r"^\s*image:\s*([a-z][a-z0-9./_-]*:[A-Za-z0-9._-]+)\s*$", compose, re.M))):
    if img.startswith("boss-community"):
        continue
    add({"type": "container", "name": img.split(":")[0], "version": img.split(":")[1], "bom-ref": img,
         "properties": [{"name": "boss:declared-in", "value": "scripts/install/community-compose.yml"},
                        {"name": "boss:pinned-by", "value": "tag (not digest)"}]})
bom = {"bomFormat": "CycloneDX", "specVersion": "1.5", "serialNumber": f"urn:uuid:{uuid.uuid4()}",
       "version": 1,
       "metadata": {"timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                    "component": {"type": "application", "name": "boss", "version": version,
                                  "bom-ref": f"boss@{version}"},
                    "properties": [{"name": "boss:sbom-scope",
                                    "value": "declared pins only; transitive dependencies not listed (run with syft for a full SBOM)"}]},
       "components": comps}
pathlib.Path(dest).write_text(json.dumps(bom, indent=2) + "\n")
print(f"sbom.sh: {len(comps)} declared components -> {dest}", file=sys.stderr)
PY
  produced+=("boss-declared-deps.cdx.json")
fi

if [[ $spdx -eq 1 ]]; then
  if [[ -f "$root/scripts/release_supply_chain.py" ]]; then
    "$root/scripts/release-supply-chain.sh" sbom --root "$root" --out "$out" --version "$version" --format spdx >/dev/null
    produced+=("boss-source.spdx.json")
  else
    echo "sbom.sh: --spdx requires scripts/release_supply_chain.py" >&2
    exit 1
  fi
fi

( cd "$out" && if command -v sha256sum >/dev/null 2>&1; then sha256sum "${produced[@]}"; else shasum -a 256 "${produced[@]}"; fi ) > "$out/SHA256SUMS"
echo "sbom.sh: wrote ${produced[*]} and SHA256SUMS to $out" >&2
