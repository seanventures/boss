"""Tests for BOSSAPP-1533: Release supply-chain integrity engine, CI template, and runbook."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import release_supply_chain as rsc  # noqa: E402

WORKFLOW_TEMPLATE = ROOT / "docs" / "maintainers" / "ci" / "release-supply-chain.workflow.yaml"
RUNBOOK_DOC = ROOT / "docs" / "enterprise" / "SUPPLY_CHAIN_INTEGRITY.md"
WRAPPER_SH = ROOT / "scripts" / "release-supply-chain.sh"
SBOM_SH = ROOT / "scripts" / "sbom.sh"


# ---------------------------------------------------------------------------
# 1. Dual-Format SBOM Generation (CycloneDX 1.5 + SPDX 2.3)
# ---------------------------------------------------------------------------


def test_dual_format_sbom_generation_on_real_repo(tmp_path: Path) -> None:
    cdx_path = tmp_path / "boss-source.cdx.json"
    spdx_path = tmp_path / "boss-source.spdx.json"

    cdx = rsc.generate_cyclonedx_sbom(ROOT, cdx_path, version="v1.3.0-test")
    spdx = rsc.generate_spdx_sbom(ROOT, spdx_path, version="v1.3.0-test")

    assert cdx_path.is_file()
    assert spdx_path.is_file()

    # Validate CycloneDX 1.5 structure
    assert cdx["bomFormat"] == "CycloneDX"
    assert cdx["specVersion"] == "1.5"
    assert cdx["serialNumber"].startswith("urn:uuid:")
    assert cdx["metadata"]["component"]["name"] == "boss"
    assert cdx["metadata"]["component"]["version"] == "v1.3.0-test"

    cdx_libs = [c for c in cdx["components"] if c["type"] == "library"]
    cdx_files = [c for c in cdx["components"] if c["type"] == "file"]
    pypi_purls = [c["purl"] for c in cdx_libs if c.get("purl", "").startswith("pkg:pypi/")]
    npm_purls = [c["purl"] for c in cdx_libs if c.get("purl", "").startswith("pkg:npm/")]

    assert len(cdx_libs) >= 10, f"Expected >= 10 real packages, got {len(cdx_libs)}"
    assert len(pypi_purls) >= 10, f"Expected >= 10 Python packages, got {len(pypi_purls)}"
    assert len(npm_purls) >= 10, f"Expected >= 10 Node/pnpm packages, got {len(npm_purls)}"
    assert any(p.startswith("pkg:npm/next@") for p in npm_purls)
    assert any(p.startswith("pkg:pypi/pydantic@") for p in pypi_purls)
    assert len(cdx_files) >= 4
    for file_comp in cdx_files:
        sha_hashes = [h for h in file_comp["hashes"] if h["alg"] == "SHA-256"]
        assert sha_hashes and re.fullmatch(r"[0-9a-f]{64}", sha_hashes[0]["content"])

    # Validate SPDX 2.3 structure
    assert spdx["spdxVersion"] == "SPDX-2.3"
    assert spdx["dataLicense"] == "CC0-1.0"
    assert spdx["SPDXID"] == "SPDXRef-DOCUMENT"
    assert spdx["documentDescribes"] == ["SPDXRef-Package-boss"]

    spdx_pkgs = [p for p in spdx["packages"] if p["SPDXID"] != "SPDXRef-Package-boss"]
    assert len(spdx_pkgs) >= 10
    spdx_purls = [
        ref["referenceLocator"]
        for pkg in spdx_pkgs
        for ref in pkg.get("externalRefs", [])
        if ref.get("referenceType") == "purl"
    ]
    assert any(p.startswith("pkg:pypi/") for p in spdx_purls)
    assert any(p.startswith("pkg:npm/") for p in spdx_purls)

    # Unique SPDXIDs across all packages and files
    all_ids = [p["SPDXID"] for p in spdx["packages"]] + [f["SPDXID"] for f in spdx["files"]]
    assert len(all_ids) == len(set(all_ids))
    assert len(spdx["files"]) >= 4
    for f_entry in spdx["files"]:
        sha_vals = [c["checksumValue"] for c in f_entry["checksums"] if c["algorithm"] == "SHA256"]
        assert sha_vals and re.fullmatch(r"[0-9a-f]{64}", sha_vals[0])
    assert any(r["relationshipType"] == "DEPENDS_ON" for r in spdx["relationships"])


def test_cli_wrapper_sbom_and_sbom_sh_spdx_integration(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["PYTHON_BIN"] = sys.executable

    out_cli = tmp_path / "cli-out"
    proc = subprocess.run(
        [
            str(WRAPPER_SH),
            "sbom",
            "--root",
            str(ROOT),
            "--out",
            str(out_cli),
            "--format",
            "both",
            "--checksums",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert (out_cli / "boss-source.cdx.json").is_file()
    assert (out_cli / "boss-source.spdx.json").is_file()
    assert (out_cli / "SHA256SUMS").is_file()
    verify_res = rsc.verify_sha256sums(out_cli / "SHA256SUMS", base_dir=out_cli, strict_extra_files=True)
    assert verify_res.ok

    # Verify scripts/sbom.sh --spdx integration works end-to-end
    out_sbom = tmp_path / "sbom-sh-out"
    proc_sbom = subprocess.run(
        [str(SBOM_SH), "--out", str(out_sbom), "--spdx"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sbom.returncode == 0, proc_sbom.stderr
    assert (out_sbom / "boss-source.spdx.json").is_file()
    assert (out_sbom / "SHA256SUMS").is_file()
    res_sbom = rsc.verify_sha256sums(out_sbom / "SHA256SUMS", base_dir=out_sbom)
    assert res_sbom.ok


# ---------------------------------------------------------------------------
# 2. SHA256SUMS Manifest Generation & Fail-Closed Tamper Detection
# ---------------------------------------------------------------------------


def test_sha256sums_generation_verification_and_tamper_detection(tmp_path: Path) -> None:
    art_a = tmp_path / "alpha.bin"
    art_b = tmp_path / "beta.json"
    art_a.write_bytes(b"BOSS release artifact alpha\n")
    art_b.write_text('{"release": "v1.3.0"}\n', encoding="utf-8")

    manifest_path = tmp_path / "SHA256SUMS"
    manifest_text = rsc.generate_sha256sums([art_b, art_a], manifest_path, base_dir=tmp_path)

    # Sorted deterministically: alpha.bin before beta.json
    lines = manifest_text.strip().splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("  alpha.bin")
    assert lines[1].endswith("  beta.json")
    assert lines[0].startswith(hashlib.sha256(art_a.read_bytes()).hexdigest())

    # Clean verification passes
    ok_res = rsc.verify_sha256sums(manifest_path, base_dir=tmp_path, strict_extra_files=True)
    assert ok_res.ok
    assert ok_res.verified == ["alpha.bin", "beta.json"]
    assert not ok_res.mismatches
    assert not ok_res.missing

    # 1-byte flip in artifact MUST fail closed
    raw = bytearray(art_a.read_bytes())
    raw[0] ^= 0x01
    art_a.write_bytes(bytes(raw))
    tampered_res = rsc.verify_sha256sums(manifest_path, base_dir=tmp_path)
    assert not tampered_res.ok
    assert len(tampered_res.mismatches) == 1
    assert tampered_res.mismatches[0]["file"] == "alpha.bin"

    # Restore art_a and delete art_b -> missing file MUST fail closed
    raw[0] ^= 0x01
    art_a.write_bytes(bytes(raw))
    art_b.unlink()
    missing_res = rsc.verify_sha256sums(manifest_path, base_dir=tmp_path)
    assert not missing_res.ok
    assert missing_res.missing == ["beta.json"]

    # Restore art_b and drop an unexpected extra file -> strict_extra_files MUST fail closed
    art_b.write_text('{"release": "v1.3.0"}\n', encoding="utf-8")
    (tmp_path / "rogue.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    extra_res = rsc.verify_sha256sums(manifest_path, base_dir=tmp_path, strict_extra_files=True)
    assert not extra_res.ok
    assert "rogue.sh" in extra_res.extra

    # Path traversal in manifest MUST fail closed
    bad_manifest = tmp_path / "BAD_SUMS"
    bad_manifest.write_text(f"{'a' * 64}  ../escape.txt\n", encoding="utf-8")
    bad_res = rsc.verify_sha256sums(bad_manifest, base_dir=tmp_path)
    assert not bad_res.ok
    assert bad_res.errors


# ---------------------------------------------------------------------------
# 3. Cryptographic Ed25519 Release Signing, Verification & Tamper Rejection
# ---------------------------------------------------------------------------


def test_ed25519_release_bundle_signing_and_tamper_rejection(tmp_path: Path) -> None:
    keys_dir = tmp_path / "keys"
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()

    priv_key = keys_dir / "release.key.pem"
    pub_key = keys_dir / "release.pub.pem"
    seed = hashlib.sha256(b"boss-release-signing-deterministic-test-seed").digest()
    rsc.generate_ed25519_keypair(priv_key, pub_key, seed=seed)

    # Create real artifacts in bundle_dir
    installer = bundle_dir / "install.sh"
    installer.write_text("#!/usr/bin/env bash\necho 'BOSS installer'\n", encoding="utf-8")
    sbom = bundle_dir / "boss-source.cdx.json"
    sbom.write_text('{"bomFormat": "CycloneDX", "specVersion": "1.5"}\n', encoding="utf-8")

    sign_res = rsc.sign_release_bundle(
        [installer, sbom],
        bundle_dir,
        method="ed25519",
        private_key_path=priv_key,
        public_key_path=pub_key,
        git_tag="v1.3.0",
    )
    assert sign_res.ok
    assert Path(sign_res.manifest_path).is_file()
    assert Path(sign_res.signature_path).is_file()
    assert Path(sign_res.bundle_metadata_path).is_file()
    assert len(sign_res.public_key_fingerprint) == 64

    # Clean verification passes
    verify_ok = rsc.verify_release_bundle(
        bundle_dir,
        method="ed25519",
        public_key_path=pub_key,
        strict_extra_files=True,
    )
    assert verify_ok.ok
    assert verify_ok.signature_valid
    assert verify_ok.checksum_result["ok"]

    # Attack 1: 1-byte tamper of signed artifact -> fails verification
    orig_installer = installer.read_bytes()
    installer.write_bytes(orig_installer + b" ")
    verify_tampered_art = rsc.verify_release_bundle(
        bundle_dir,
        method="ed25519",
        public_key_path=pub_key,
    )
    assert not verify_tampered_art.ok
    assert verify_tampered_art.signature_valid  # manifest wasn't altered, artifact was
    assert not verify_tampered_art.checksum_result["ok"]

    # Attack 2: Attacker ALSO rewrites SHA256SUMS to match the tampered artifact -> signature MUST reject!
    rsc.generate_sha256sums([installer, sbom], bundle_dir / "SHA256SUMS", base_dir=bundle_dir)
    verify_tampered_manifest = rsc.verify_release_bundle(
        bundle_dir,
        method="ed25519",
        public_key_path=pub_key,
    )
    assert not verify_tampered_manifest.ok
    assert not verify_tampered_manifest.signature_valid

    # Restore clean artifact & re-sign, then verify wrong public key rejects
    installer.write_bytes(orig_installer)
    rsc.sign_release_bundle(
        [installer, sbom],
        bundle_dir,
        method="ed25519",
        private_key_path=priv_key,
        public_key_path=pub_key,
    )
    wrong_priv = keys_dir / "other.key.pem"
    wrong_pub = keys_dir / "other.pub.pem"
    rsc.generate_ed25519_keypair(
        wrong_priv,
        wrong_pub,
        seed=hashlib.sha256(b"different-untrusted-key").digest(),
    )
    verify_wrong_key = rsc.verify_release_bundle(
        bundle_dir,
        method="ed25519",
        public_key_path=wrong_pub,
    )
    assert not verify_wrong_key.ok
    assert not verify_wrong_key.signature_valid


# ---------------------------------------------------------------------------
# 4. CI Action SHA-Pinning Audit
# ---------------------------------------------------------------------------


def test_audit_ci_action_pins_catches_floating_tags_and_passes_release_template(tmp_path: Path) -> None:
    # Unpinned workflow with @v4 and @main must fail
    bad_wf = tmp_path / "unpinned.yml"
    bad_wf.write_text(
        """name: Bad CI
on: [push]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@main
      - uses: ./.github/actions/local-helper
      - uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2
""",
        encoding="utf-8",
    )

    bad_report = rsc.audit_ci_action_pins([bad_wf], fail_on_unpinned=True)
    assert not bad_report["ok"]
    assert not bad_report["passed"]
    assert bad_report["exit_code"] == 1
    assert bad_report["total_uses"] == 3  # local ./.github/actions/... is exempt
    assert bad_report["pinned_count"] == 1
    assert bad_report["unpinned_count"] == 2
    flagged_refs = {f["ref"] for f in bad_report["findings"]}
    assert flagged_refs == {"v4", "main"}

    # Our copy-ready release supply-chain workflow template MUST pass 100%
    assert WORKFLOW_TEMPLATE.is_file()
    good_report = rsc.audit_ci_action_pins([WORKFLOW_TEMPLATE], fail_on_unpinned=True, root=ROOT)
    assert good_report["ok"], f"Unpinned actions found in template: {good_report['findings']}"
    assert good_report["passed"]
    assert good_report["exit_code"] == 0
    assert good_report["unpinned_count"] == 0
    assert good_report["pinned_count"] >= 6


# ---------------------------------------------------------------------------
# 5. Container Image Digest-Pinning Audit
# ---------------------------------------------------------------------------


def test_audit_container_image_pins_catches_floating_and_passes_digests(tmp_path: Path) -> None:
    bad_compose = tmp_path / "docker-compose.yml"
    bad_compose.write_text(
        """services:
  secrets:
    image: infisical/infisical:latest-postgres
  proxy:
    image: nginx:latest
  cache:
    image: redis:7-alpine
  pinned:
    image: python:3.11-slim-bookworm@sha256:a36c24f9cbdf4fd0f52d67f0823eeac19c2028c637cecc392d97f980d4fec56b
""",
        encoding="utf-8",
    )

    report = rsc.audit_container_image_pins([bad_compose], fail_on_unpinned=True)
    assert not report["ok"]
    assert report["exit_code"] == 1
    assert report["total_images"] == 4
    assert report["pinned_count"] == 1
    assert report["unpinned_count"] == 3
    assert report["floating_latest_count"] == 2
    flagged = {f["image"]: f["category"] for f in report["findings"]}
    assert flagged["infisical/infisical:latest-postgres"] == "floating_tag"
    assert flagged["nginx:latest"] == "floating_tag"
    assert flagged["redis:7-alpine"] == "missing_digest"

    # Digest-pinned Dockerfile & Helm values pass 100%
    good_df = tmp_path / "Dockerfile"
    good_df.write_text(
        """FROM python:3.11-slim-bookworm@sha256:a36c24f9cbdf4fd0f52d67f0823eeac19c2028c637cecc392d97f980d4fec56b AS builder
RUN echo build
FROM builder AS runtime
FROM scratch
""",
        encoding="utf-8",
    )
    good_helm = tmp_path / "values.yaml"
    good_helm.write_text(
        """app:
  image:
    repository: ghcr.io/seanventures/boss-api
    tag: v1.3.0
    digest: sha256:a36c24f9cbdf4fd0f52d67f0823eeac19c2028c637cecc392d97f980d4fec56b
""",
        encoding="utf-8",
    )
    good_report = rsc.audit_container_image_pins([good_df, good_helm], fail_on_unpinned=True)
    assert good_report["ok"], good_report["findings"]
    assert good_report["exit_code"] == 0
    assert good_report["pinned_count"] == 2
    assert good_report["unpinned_count"] == 0

    # Real repo check: scripts/install/community-compose.yml has infisical:latest-postgres
    real_compose = ROOT / "scripts" / "install" / "community-compose.yml"
    real_report = rsc.audit_container_image_pins([real_compose], fail_on_unpinned=True, root=ROOT)
    assert any(
        "infisical/infisical:latest-postgres" in f["image"] for f in real_report["findings"]
    )


# ---------------------------------------------------------------------------
# 6. Dependency Audit + Deterministic High-Severity SAST Gate
# ---------------------------------------------------------------------------


def test_sast_and_dependency_gate_catches_high_severity_and_passes_clean(tmp_path: Path) -> None:
    # Vulnerable Python file (yaml.load without SafeLoader, shell=True interpolation, eval, hardcoded key)
    bad_dir = tmp_path / "bad_src"
    bad_dir.mkdir()
    pem_hdr = "-" * 5 + "BEGIN RSA PRIVATE KEY" + "-" * 5
    (bad_dir / "vuln.py").write_text(
        f"""import os
import subprocess
import yaml

SECRET_KEY = "{pem_hdr}"

def load_cfg(raw: str):
    return yaml.load(raw)

def run_cmd(user_arg: str):
    return subprocess.run(f"echo {{user_arg}}", shell=True)

def evaluate_req(request):
    return eval(request.body)
""",
        encoding="utf-8",
    )

    sast_bad = rsc.scan_sast_high_severity([bad_dir], root=bad_dir)
    assert not sast_bad["ok"]
    rule_ids = {f["rule_id"] for f in sast_bad["findings"]}
    assert rule_ids == {"SAST-001", "SAST-002", "SAST-003", "SAST-004"}

    # Clean Python + JS code passes
    clean_dir = tmp_path / "clean_src"
    clean_dir.mkdir()
    (clean_dir / "safe.py").write_text(
        """import subprocess
import yaml

def load_safe(raw: str):
    a = yaml.safe_load(raw)
    b = yaml.load(raw, Loader=yaml.SafeLoader)
    return a, b

def run_safe(arg: str):
    return subprocess.run(["echo", arg], shell=False, check=True)
""",
        encoding="utf-8",
    )
    (clean_dir / "safe.ts").write_text(
        """export function greet(name: string): string {
  return `hello ${name}`;
}
""",
        encoding="utf-8",
    )

    # Low/moderate pip-audit JSON + clean SAST -> exit_code 0
    low_audit = tmp_path / "pip-audit-low.json"
    low_audit.write_text(
        json.dumps(
            {
                "dependencies": [
                    {
                        "name": "requests",
                        "version": "2.32.3",
                        "vulns": [{"id": "CVE-2025-0001", "severity": "moderate"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    report_json = tmp_path / "gate-clean.json"
    report_md = tmp_path / "gate-clean.md"
    clean_gate = rsc.audit_dependency_and_sast_gate(
        ROOT,
        pip_audit_json=low_audit,
        sast_paths=[clean_dir],
        report_json=report_json,
        report_markdown=report_md,
    )
    assert clean_gate["ok"]
    assert clean_gate["exit_code"] == 0
    assert clean_gate["python_deps"]["runtime_pin_count"] >= 10
    assert report_json.is_file()
    assert report_md.is_file()
    assert "PASS" in report_md.read_text(encoding="utf-8")

    # High-severity pip-audit vuln -> fails closed with exit_code 1
    high_audit = tmp_path / "pip-audit-high.json"
    high_audit.write_text(
        json.dumps(
            {
                "dependencies": [
                    {
                        "name": "cryptography",
                        "version": "41.0.0",
                        "vulns": [{"id": "GHSA-HIGH-1533", "severity": "high"}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    fail_gate = rsc.audit_dependency_and_sast_gate(
        ROOT,
        pip_audit_json=high_audit,
        sast_paths=[bad_dir],
        report_json=tmp_path / "gate-fail.json",
        report_markdown=tmp_path / "gate-fail.md",
    )
    assert not fail_gate["ok"]
    assert fail_gate["exit_code"] == 1
    assert fail_gate["python_deps"]["blocking_ids"] == ["GHSA-HIGH-1533"]
    assert fail_gate["sast"]["finding_count"] == 4
    md_text = (tmp_path / "gate-fail.md").read_text(encoding="utf-8")
    assert "FAIL" in md_text
    assert "GHSA-HIGH-1533" in md_text
    assert "SAST-002" in md_text


# ---------------------------------------------------------------------------
# 7. Enterprise Verification Runbook Sanity Check
# ---------------------------------------------------------------------------


def test_enterprise_supply_chain_runbook_contains_required_commands() -> None:
    assert RUNBOOK_DOC.is_file()
    text = RUNBOOK_DOC.read_text(encoding="utf-8")
    assert "cosign verify-blob" in text
    assert "sha256sum -c SHA256SUMS" in text
    assert "git tag -v" in text
    assert "CycloneDX 1.5" in text
    assert "SPDX 2.3" in text
    assert "docs/maintainers/ci/release-supply-chain.workflow.yaml" in text
