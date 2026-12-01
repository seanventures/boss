"""Comprehensive tests for Wave 5 Enterprise Compliance & Assurance Evidence Pack (v1.3.1).

Proves:
1. All 3 compliance frameworks (SOC 2 Type II, ISO/IEC 27001:2022, NIST AI RMF 1.0)
   cover every required control ID and have 100% ``verified`` status with 0 missing
   proof files on disk.
2. All 14 highlighted Wave 1-4 security/governance proof test suites are referenced
   and verified with exact SHA-256 digests matching live file bytes.
3. Live RBAC operation counts match ``tests/identity/matrix.yaml`` with 0 undeclared
   operations, and identity catalogue counts match ``packages/identity/catalogue.yaml``.
4. Target release is ``v1.3.1`` (not ``v2.0.0``) with an explicit non-certification
   disclaimer.
5. Manifest, SHA-256 fingerprint, and Markdown rendering are 100% deterministic.
6. ``scripts/generate_compliance_evidence_pack.py --check`` passes with 0 drift against
   committed ``docs/enterprise/COMPLIANCE_SOC2_ISO_NIST.md`` and
   ``docs/enterprise/compliance-evidence-manifest.json``, and catches drift cleanly.
7. Fail-closed behavior when a referenced proof file is missing or when the RBAC
   matrix contains an undeclared route or is absent.
8. FastAPI router ``GET /v1/enterprise/compliance-evidence`` declares
   ``@permit(P.ASSURANCE_READ, scope=Scope.org())``, is mounted in ``apps.api.app.main``,
   and serves live structured compliance evidence cleanly.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import yaml
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from boss_engine.identity import P, Scope
from boss_engine.identity.declarations import Permit, access_of
from boss_engine.services.compliance_evidence import (
    DEFAULT_MANIFEST_REL_PATH,
    DEFAULT_MARKDOWN_REL_PATH,
    FRAMEWORK_ORDER,
    TARGET_RELEASE,
    ControlSpec,
    FrameworkSpec,
    build_compliance_manifest,
    default_repo_root,
    inspect_identity_catalogue,
    inspect_rbac_matrix,
    render_compliance_json,
    render_compliance_markdown,
    write_or_check_evidence_pack,
)

REPO_ROOT = default_repo_root()

EXPECTED_SOC2_CONTROLS = {
    "CC6.1",
    "CC6.2",
    "CC6.3",
    "CC6.6",
    "CC6.7",
    "CC6.8",
    "CC7.1",
    "CC7.2",
    "CC7.3",
    "CC7.4",
    "CC8.1",
    "CC9.1",
    "CC9.2",
}

EXPECTED_ISO_CONTROLS = {
    "A.5.15",
    "A.5.18",
    "A.5.24",
    "A.5.30",
    "A.8.2",
    "A.8.9",
    "A.8.15",
    "A.8.16",
    "A.8.20",
    "A.8.24",
    "A.8.25",
    "A.8.32",
}

EXPECTED_NIST_CONTROLS = {
    "GOVERN 1.1",
    "GOVERN 1.2",
    "GOVERN 1.3",
    "GOVERN 1.4",
    "GOVERN 1.5",
    "MAP 1.1",
    "MAP 2.1",
    "MAP 3.1",
    "MAP 4.1",
    "MAP 5.1",
    "MEASURE 2.1",
    "MEASURE 2.5",
    "MEASURE 2.6",
    "MEASURE 2.7",
    "MEASURE 2.8",
    "MEASURE 2.10",
    "MEASURE 2.11",
    "MANAGE 1.1",
    "MANAGE 1.3",
    "MANAGE 2.2",
    "MANAGE 2.4",
    "MANAGE 3.1",
    "MANAGE 4.1",
}

HIGHLIGHTED_PROOF_SUITES = (
    "engine/tests/test_separation_of_duties.py",
    "scripts/tests/test_encrypted_backups_1530.py",
    "engine/tests/test_install_credentials_1536.py",
    "engine/tests/test_the_app_role_cannot_change_the_schema.py",
    "engine/tests/test_run_data_keys.py",
    "engine/tests/test_sandbox_loopback_isolation_1537.py",
    "engine/tests/test_ledger_purge_owner_only_1544.py",
    "engine/tests/test_siem_forward_security_1531.py",
    "engine/tests/test_mcp_auth_and_allowlist_1532.py",
    "engine/tests/test_ssh_host_key_verification_1529.py",
    "engine/tests/test_itsm_iam_connectors_1549.py",
    "engine/tests/test_api_gateway_onboarding_1127_1282.py",
    "engine/tests/test_sre_incident_squad_910.py",
    "scripts/tests/test_boss_merge_gate_1547.py",
)


def test_all_three_frameworks_are_100_percent_verified_with_zero_missing_proofs() -> None:
    manifest = build_compliance_manifest(REPO_ROOT)

    assert manifest["target_release"] == TARGET_RELEASE == "v1.3.1"
    assert "v2.0.0" not in manifest["target_release"]
    assert manifest["all_verified"] is True
    assert manifest["overall_status"] == "verified"
    assert tuple(manifest["frameworks"].keys()) == FRAMEWORK_ORDER

    assert manifest["summary"]["frameworks_total"] == 3
    assert manifest["summary"]["controls_missing_evidence"] == 0
    assert manifest["summary"]["unique_artifacts_missing"] == 0
    assert manifest["summary"]["coverage_pct"] == 100.0
    assert manifest["summary"]["controls_verified"] == manifest["summary"]["controls_total"]

    for fw_key, expected_ids in (
        ("soc2_type_ii", EXPECTED_SOC2_CONTROLS),
        ("iso_27001_2022", EXPECTED_ISO_CONTROLS),
        ("nist_ai_rmf_1_0", EXPECTED_NIST_CONTROLS),
    ):
        fw_summary = manifest["framework_summaries"][fw_key]
        fw = manifest["frameworks"][fw_key]
        assert fw_summary["status"] == "verified"
        assert fw_summary["coverage_pct"] == 100.0
        assert fw_summary["missing_evidence_controls"] == 0
        assert fw_summary["verified_controls"] == len(expected_ids)

        actual_ids = {ctrl["control_id"] for ctrl in fw["controls"]}
        assert actual_ids == expected_ids

        for ctrl in fw["controls"]:
            assert ctrl["status"] == "verified", f"{fw_key}:{ctrl['control_id']} not verified"
            assert ctrl["missing_artifacts"] == []
            assert len(ctrl["implementation_modules"]) >= 1
            assert len(ctrl["proof_tests"]) >= 1
            assert len(ctrl["enterprise_docs"]) >= 1
            for rec in (
                *ctrl["implementation_modules"],
                *ctrl["proof_tests"],
                *ctrl["enterprise_docs"],
            ):
                assert rec["exists"] is True
                assert isinstance(rec["sha256"], str) and len(rec["sha256"]) == 64
                assert rec["bytes"] > 0


def test_all_highlighted_security_proof_suites_have_exact_sha256_digests() -> None:
    manifest = build_compliance_manifest(REPO_ROOT)
    artifacts = manifest["artifacts"]

    for rel_path in HIGHLIGHTED_PROOF_SUITES:
        assert rel_path in artifacts, f"Missing highlighted proof suite in manifest: {rel_path}"
        rec = artifacts[rel_path]
        assert rec["exists"] is True
        assert rec["kind"] == "proof_test"
        expected_sha = hashlib.sha256((REPO_ROOT / rel_path).read_bytes()).hexdigest()
        assert rec["sha256"] == expected_sha
        assert rec["bytes"] == (REPO_ROOT / rel_path).stat().st_size


def test_live_rbac_matrix_and_identity_catalogue_counts_match_disk_truth() -> None:
    raw_matrix = yaml.safe_load((REPO_ROOT / "tests/identity/matrix.yaml").read_text(encoding="utf-8"))
    expected_total = len(raw_matrix)
    expected_permit = sum(1 for v in raw_matrix.values() if str(v[0]).startswith("permit "))
    expected_public = sum(1 for v in raw_matrix.values() if str(v[0]).startswith("public:"))
    expected_auth = sum(
        1
        for v in raw_matrix.values()
        if str(v[0]) == "authenticated"
        or str(v[0]).startswith("authenticated:")
        or str(v[0]).startswith("authenticated ")
    )

    rbac = inspect_rbac_matrix(REPO_ROOT)
    assert rbac["exists"] is True
    assert rbac["total"] == expected_total
    assert rbac["permit"] == expected_permit
    assert rbac["public"] == expected_public
    assert rbac["authenticated"] == expected_auth
    assert rbac["undeclared"] == 0
    assert rbac["permit"] + rbac["public"] + rbac["authenticated"] == rbac["total"]
    assert rbac["deny_by_default_verified"] is True
    assert rbac["sha256"] == hashlib.sha256(
        (REPO_ROOT / "tests/identity/matrix.yaml").read_bytes()
    ).hexdigest()

    raw_cat = yaml.safe_load(
        (REPO_ROOT / "packages/identity/catalogue.yaml").read_text(encoding="utf-8")
    )
    cat = inspect_identity_catalogue(REPO_ROOT)
    assert cat["exists"] is True
    assert cat["total_roles"] == len(raw_cat["access_roles"])
    assert cat["human_roles"] == 5
    assert cat["system_roles"] == len(raw_cat["access_roles"]) - 5
    assert cat["total_permissions"] == sum(
        len(c["permissions"]) for c in raw_cat["categories"]
    )
    assert cat["mfa_required_roles"] == ["owner", "admin", "auditor"]
    assert cat["sha256"] == hashlib.sha256(
        (REPO_ROOT / "packages/identity/catalogue.yaml").read_bytes()
    ).hexdigest()


def test_deterministic_manifest_markdown_and_zero_drift_against_committed_docs() -> None:
    manifest_a = build_compliance_manifest(REPO_ROOT)
    manifest_b = build_compliance_manifest(REPO_ROOT)

    assert manifest_a == manifest_b
    assert manifest_a["evidence_fingerprint_sha256"] == manifest_b["evidence_fingerprint_sha256"]
    assert len(manifest_a["evidence_fingerprint_sha256"]) == 64

    json_a = render_compliance_json(manifest_a)
    json_b = render_compliance_json(manifest_b)
    assert json_a == json_b

    md_a = render_compliance_markdown(manifest_a)
    md_b = render_compliance_markdown(manifest_b)
    assert md_a == md_b
    assert "v1.3.1" in md_a
    assert "v2.0.0" not in md_a
    assert "BOSS holds no third-party security certification" in md_a

    # Committed files must match generated output with 0 drift
    committed_md = REPO_ROOT / DEFAULT_MARKDOWN_REL_PATH
    committed_json = REPO_ROOT / DEFAULT_MANIFEST_REL_PATH
    assert committed_md.is_file()
    assert committed_json.is_file()
    assert committed_md.read_text(encoding="utf-8") == md_a
    assert committed_json.read_text(encoding="utf-8") == json_a

    # CLI --check mode must exit 0 cleanly
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/generate_compliance_evidence_pack.py"),
            "--check",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI --check failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["all_verified"] is True
    assert payload["target_release"] == "v1.3.1"


def test_fail_closed_when_proof_file_is_missing_on_disk(tmp_path: Path) -> None:
    # Seed minimal valid RBAC matrix, catalogue, implementation module, and doc
    (tmp_path / "tests/identity").mkdir(parents=True)
    (tmp_path / "tests/identity/matrix.yaml").write_text(
        '"GET /health": ["public:liveness", "OAPVU"]\n'
        '"GET /v1/enterprise/compliance-evidence": ["permit assurance:read @ org", "OAPVU"]\n',
        encoding="utf-8",
    )
    (tmp_path / "packages/identity").mkdir(parents=True)
    (tmp_path / "packages/identity/catalogue.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "access_roles": [
                    {"key": "owner", "mfa_required": True},
                    {"key": "system_worker", "system": True},
                ],
                "system_principals": [{"id": "sys_worker", "access_role": "system_worker"}],
                "passport_presets": [{"key": "baseline", "permissions": []}],
                "categories": [
                    {
                        "category": "Assurance",
                        "permissions": [
                            {"key": "assurance:read", "flags": ["delegable"]},
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "engine/boss_engine/services").mkdir(parents=True)
    (tmp_path / "engine/boss_engine/services/sample.py").write_text("# impl\n", encoding="utf-8")
    (tmp_path / "docs/enterprise").mkdir(parents=True)
    (tmp_path / "docs/enterprise/CONTROLS.md").write_text("# controls\n", encoding="utf-8")

    missing_proof_fw = (
        FrameworkSpec(
            key="soc2_type_ii",
            name="SOC 2 Type II",
            standard_version="Test",
            description="Test missing proof",
            controls=(
                ControlSpec(
                    control_id="CC6.1",
                    domain="Access",
                    title="Missing Proof Test",
                    owner="BOSS",
                    boss_control_summary="Should fail closed when proof is absent.",
                    customer_responsibility="None",
                    implementation_modules=("engine/boss_engine/services/sample.py",),
                    proof_tests=("engine/tests/test_nonexistent_proof.py",),
                    enterprise_docs=("docs/enterprise/CONTROLS.md",),
                ),
            ),
        ),
    )

    manifest = build_compliance_manifest(tmp_path, frameworks=missing_proof_fw)
    assert manifest["all_verified"] is False
    assert manifest["overall_status"] == "missing_evidence"
    assert manifest["framework_summaries"]["soc2_type_ii"]["status"] == "missing_evidence"
    assert manifest["framework_summaries"]["soc2_type_ii"]["missing_evidence_controls"] == 1
    ctrl = manifest["frameworks"]["soc2_type_ii"]["controls"][0]
    assert ctrl["status"] == "missing_evidence"
    assert ctrl["missing_artifacts"] == ["engine/tests/test_nonexistent_proof.py"]

    # Both --check and --write refuse to succeed when evidence is missing
    ok_check, msgs_check, _ = write_or_check_evidence_pack(
        tmp_path, check=True, frameworks=missing_proof_fw
    )
    assert ok_check is False
    assert any("test_nonexistent_proof.py" in m for m in msgs_check)

    ok_write, msgs_write, _ = write_or_check_evidence_pack(
        tmp_path, check=False, frameworks=missing_proof_fw
    )
    assert ok_write is False
    assert any("test_nonexistent_proof.py" in m for m in msgs_write)


def test_fail_closed_on_undeclared_rbac_operation_and_doc_drift(tmp_path: Path) -> None:
    (tmp_path / "tests/identity").mkdir(parents=True)
    (tmp_path / "tests/identity/matrix.yaml").write_text(
        '"GET /v1/unprotected": ["UNDECLARED", "-"]\n',
        encoding="utf-8",
    )
    (tmp_path / "packages/identity").mkdir(parents=True)
    (tmp_path / "packages/identity/catalogue.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "access_roles": [{"key": "owner", "mfa_required": True}],
                "system_principals": [],
                "passport_presets": [],
                "categories": [
                    {"category": "Core", "permissions": [{"key": "assurance:read", "flags": []}]}
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "engine/boss_engine/services").mkdir(parents=True)
    (tmp_path / "engine/boss_engine/services/sample.py").write_text("# impl\n", encoding="utf-8")
    (tmp_path / "engine/tests").mkdir(parents=True)
    (tmp_path / "engine/tests/test_sample_proof.py").write_text("# proof\n", encoding="utf-8")
    (tmp_path / "docs/enterprise").mkdir(parents=True)
    (tmp_path / "docs/enterprise/CONTROLS.md").write_text("# controls\n", encoding="utf-8")

    valid_fw = (
        FrameworkSpec(
            key="soc2_type_ii",
            name="SOC 2 Type II",
            standard_version="Test",
            description="Test RBAC gate",
            controls=(
                ControlSpec(
                    control_id="CC6.3",
                    domain="Access",
                    title="RBAC Gate Test",
                    owner="BOSS",
                    boss_control_summary="Requires 0 undeclared operations.",
                    customer_responsibility="None",
                    implementation_modules=("engine/boss_engine/services/sample.py",),
                    proof_tests=("engine/tests/test_sample_proof.py",),
                    enterprise_docs=("docs/enterprise/CONTROLS.md",),
                ),
            ),
        ),
    )

    # Undeclared operation causes fail-closed refusal
    manifest = build_compliance_manifest(tmp_path, frameworks=valid_fw)
    assert manifest["rbac_matrix"]["undeclared"] == 1
    assert manifest["rbac_matrix"]["deny_by_default_verified"] is False
    assert manifest["all_verified"] is False
    assert manifest["overall_status"] == "missing_evidence"

    # Once RBAC matrix is clean, --write succeeds and --check detects manual drift
    (tmp_path / "tests/identity/matrix.yaml").write_text(
        '"GET /v1/enterprise/compliance-evidence": ["permit assurance:read @ org", "OAPVU"]\n',
        encoding="utf-8",
    )
    ok_write, _, _ = write_or_check_evidence_pack(tmp_path, check=False, frameworks=valid_fw)
    assert ok_write is True

    ok_check, _, _ = write_or_check_evidence_pack(tmp_path, check=True, frameworks=valid_fw)
    assert ok_check is True

    # Introduce drift in the committed Markdown doc
    md_file = tmp_path / DEFAULT_MARKDOWN_REL_PATH
    md_file.write_text(md_file.read_text(encoding="utf-8") + "\n<!-- drift -->\n", encoding="utf-8")
    ok_drifted, msgs_drifted, _ = write_or_check_evidence_pack(
        tmp_path, check=True, frameworks=valid_fw
    )
    assert ok_drifted is False
    assert any("drift" in m.lower() for m in msgs_drifted)


def test_api_router_permission_declaration_and_fastapi_response() -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    from apps.api.app.routers import compliance_evidence as ce_router

    # Verify route permission decorator is @permit(P.ASSURANCE_READ, scope=Scope.org())
    routes = [
        r
        for r in ce_router.router.routes
        if isinstance(r, APIRoute) and r.path == "/v1/enterprise/compliance-evidence"
    ]
    assert len(routes) == 1
    route = routes[0]
    assert "GET" in (route.methods or set())

    declaration = access_of(route.endpoint)
    assert isinstance(declaration, Permit)
    assert declaration.permission == P.ASSURANCE_READ
    assert declaration.scope == Scope.org()

    # Verify endpoint behavior via FastAPI TestClient
    app = FastAPI()
    app.include_router(ce_router.router)
    client = TestClient(app)

    resp = client.get("/v1/enterprise/compliance-evidence")
    assert resp.status_code == 200
    body = resp.json()
    assert body["target_release"] == "v1.3.1"
    assert body["all_verified"] is True
    assert body["overall_status"] == "verified"
    assert set(body["framework_summaries"].keys()) == set(FRAMEWORK_ORDER)
    assert body["framework_summaries"]["soc2_type_ii"]["name"] == "SOC 2 Type II"
    assert body["framework_summaries"]["iso_27001_2022"]["name"] == "ISO/IEC 27001:2022"
    assert body["framework_summaries"]["nist_ai_rmf_1_0"]["name"] == "NIST AI RMF 1.0"
    assert body["rbac_matrix"]["undeclared"] == 0
    assert body["rbac_matrix"]["total"] > 0
    assert "engine/tests/test_separation_of_duties.py" in body["artifacts"]
    assert "markdown" not in body

    # Filter to a single framework + request markdown
    resp_filtered = client.get(
        "/v1/enterprise/compliance-evidence",
        params={"framework": "nist_ai_rmf_1_0", "include_markdown": "true"},
    )
    assert resp_filtered.status_code == 200
    filtered_body = resp_filtered.json()
    assert list(filtered_body["frameworks"].keys()) == ["nist_ai_rmf_1_0"]
    assert "markdown" in filtered_body
    assert "NIST AI RMF 1.0" in filtered_body["markdown"]

    # Reject unknown framework key with 422
    resp_bad = client.get(
        "/v1/enterprise/compliance-evidence",
        params={"framework": "unknown_framework"},
    )
    assert resp_bad.status_code == 422


def test_compliance_evidence_router_is_mounted_in_main_app() -> None:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    from apps.api.app.main import app as main_app

    mounted = [
        r
        for r in main_app.routes
        if isinstance(r, APIRoute) and r.path == "/v1/enterprise/compliance-evidence"
    ]
    assert len(mounted) == 1
    declaration = access_of(mounted[0].endpoint)
    assert isinstance(declaration, Permit)
    assert declaration.permission == P.ASSURANCE_READ
    assert declaration.scope == Scope.org()
