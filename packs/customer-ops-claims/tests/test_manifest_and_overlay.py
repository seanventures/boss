"""The pack manifest validates, is sealed, names files that exist, and every acceptance test
it promises is implemented; the overlay customizes only what overlay_schema declares."""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from boss_engine.packs import compute_checksum, validate_manifest, validate_overlay
from claims_app.config import AUTHORITY_ROLES, ConfigError, build_config

PACK = Path(__file__).resolve().parents[1]
ROOT = PACK.parents[1]
MANIFEST = yaml.safe_load((PACK / "boss-pack.yaml").read_text())


def test_the_manifest_validates_and_is_sealed():
    assert validate_manifest(MANIFEST) == []
    assert MANIFEST["integrity"]["checksum"] == compute_checksum(MANIFEST), (
        "boss-pack.yaml changed after sealing: run scripts/seal_pack.py packs/customer-ops-claims")
    check = subprocess.run([sys.executable, str(ROOT / "scripts" / "seal_pack.py"), "--check",
                            str(PACK)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


def test_every_path_the_manifest_names_exists():
    paths = [MANIFEST["app"]["starter"]["path"], MANIFEST["guardrails"]["risk_policy"]["path"]]
    paths += [d["path"] for d in MANIFEST["docs"]]
    paths += [d["path"] for d in MANIFEST["ops"]["dashboards"] if d.get("path")]
    paths += [r["path"] for r in MANIFEST["ops"]["runbooks"]]
    for control in MANIFEST["evidence"]["control_mapping"]:
        if control["maps_to"].startswith("app/"):
            file, _, symbol = control["maps_to"].partition("#")
            paths.append(file)
            if symbol:
                assert symbol in (PACK / file).read_text(), control
    missing = [p for p in paths if not (PACK / p).exists()]
    assert not missing, missing


def test_every_audited_event_the_manifest_promises_is_emitted_by_the_code():
    code = "\n".join(p.read_text() for p in (PACK / "app" / "claims_app").glob("*.py"))
    emitted = set(re.findall(r'"((?:claim|coverage|fraud|ai|document|siu|reserve|payout|'
                             r'approval|sla|auth)\.[a-z_]+)"', code))
    emitted |= {f"claim.{s}" for s in ("declined", "withdrawn")}      # f"claim.{state}"
    emitted |= {f"approval.{s}" for s in ("approved", "rejected")}    # f"approval.{status}"
    emitted |= {f"sla.{s}" for s in ("at_risk", "breached")}          # f"sla.{state}"
    promised = set(MANIFEST["evidence"]["audit_trail"]["events"])
    assert promised <= emitted, promised - emitted


def test_every_acceptance_test_is_implemented():
    """Each manifest acceptance test id has a test named test_at_<id> in this directory."""
    names = set()
    for path in Path(__file__).parent.glob("test_*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_at_"):
                names.add(node.name)
    wanted = {"test_at_" + t["id"].replace("-", "_") for t in MANIFEST["acceptance_tests"]}
    assert wanted <= names, sorted(wanted - names)


def test_the_example_overlay_is_valid():
    overlay = yaml.safe_load((PACK / "overlay.example.yaml").read_text())
    assert validate_overlay(overlay, MANIFEST) == []
    build_config(overlay, MANIFEST)


def test_at_overlay_customizes():
    config = build_config({"limits": {"adjuster_payout_limit": 5000},
                           "rules": {"siu_score_threshold": 40, "currency": "EUR"}}, MANIFEST)
    assert config.payout_limit_minor("adjuster") == 500_000
    assert config.rule("siu_score_threshold") == 40 and config.rule("currency") == "EUR"
    assert config.payout_limit_minor("senior_adjuster") == 5_000_000       # default kept
    with pytest.raises(ConfigError) as unknown:
        build_config({"limits": {"intern_payout_limit": 1}}, MANIFEST)
    assert "intern_payout_limit" in str(unknown.value)
    with pytest.raises(ConfigError) as typed:
        build_config({"rules": {"auto_assign": "yes"}}, MANIFEST)
    assert "auto_assign" in str(typed.value)
    with pytest.raises(ConfigError) as ladder:
        build_config({"limits": {"claims_manager_payout_limit": 100}}, MANIFEST)
    assert "must not decrease" in str(ladder.value)


def test_the_overlay_drives_the_service(clock):
    from conftest import fnol_payload, live_policy, make_service
    service = make_service(clock, {"limits": {"fast_track_max": 100}})
    people = {"intake": {"id": "stf_intake_agent_1", "kind": "user", "role": "intake_agent"}}
    claim = service.submit_fnol(people["intake"], fnol_payload(live_policy(service, clock),
                                                               clock))
    assert claim["queue"] == "standard"                 # 1,200.37 is above a 100 fast track


def test_approval_limits_in_the_manifest_match_the_overlay_defaults():
    defaults = MANIFEST["overlay_schema"]["limits"]["keys"]
    for row in MANIFEST["guardrails"]["approval_limits"]:
        assert row["approver_role"] in AUTHORITY_ROLES
        key = f"{row['approver_role']}_{row['action']}_limit"
        assert defaults[key]["default"] == row["limit_usd"], key


def test_the_risk_policy_keeps_money_and_authority_high_risk():
    from fnmatch import fnmatch
    policy = yaml.safe_load((PACK / "boss.risk.yaml").read_text())
    globs = [g for area in policy["sensitive_areas"].values() for g in area]
    for path in ("app/claims_app/service.py", "app/claims_app/config.py",
                 "app/claims_app/api.py", "app/claims_app/portal.py",
                 "app/claims_app/fraud.py", "app/db/001_claims.sql", "boss-pack.yaml"):
        assert any(fnmatch(path, g) for g in globs), path
    # every module of the app is covered (the repository's own rule for its roots)
    for module in (PACK / "app" / "claims_app").glob("*.py"):
        rel = module.relative_to(PACK).as_posix()
        if module.name in ("__init__.py", "main.py", "seed.py", "synthetic.py"):
            continue
        assert any(fnmatch(rel, g) for g in globs), rel
