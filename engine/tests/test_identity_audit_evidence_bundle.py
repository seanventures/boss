"""The signed audit evidence bundle, its offline verifier, and the org data-residency tag
(enterprise basics, P1; identity/audit_export.py, identity/residency.py).

A bundle is a zip of audit.json + audit.csv + manifest.json + manifest.sig. The manifest carries a
sha256 and size for each payload file and the org's residency tag; manifest.sig is an Ed25519
signature over manifest.json's exact bytes, with the PUBLIC JWK embedded so a recipient verifies
offline (no database, no network). Any tamper — a changed payload byte, a changed manifest, a
smuggled extra file, a dropped event — turns verify_bundle red with words.
"""
from __future__ import annotations

import base64
import io
import json
import zipfile
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from boss_engine.identity import audit, audit_export, residency, vault
from boss_engine.identity.audit import Outcome, SecurityEvent
from engine.tests.identity_s5_support import (  # noqa: F401  (db, s5_engine: fixtures)
    ORG,
    community_install,
    db,
    fake_claim,
    s5_engine,
    settings,
)

NOW = datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc)
MASTER_KEY = base64.b64encode(b"evidence-master-key-32-bytes!!!!"[:32]).decode()


@pytest.fixture(autouse=True)
def master_key(monkeypatch):
    monkeypatch.setenv("BOSS_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("BOSS_MASTER_KEY_FILE", raising=False)
    vault.reset_master_key_cache()
    yield
    vault.reset_master_key_cache()


def _claimed(db):
    community_install(db)
    return fake_claim(db, name="Param", email="param@example.com", via="setup_token", now=NOW,
                      cfg=settings())


def _some_events(db, owner, n=4):
    for i in range(n):
        audit.record(SecurityEvent(org_id=ORG, event_type="user.updated", outcome=Outcome.SUCCESS,
                                   actor_principal_id=owner.principal_id, actor_kind="user",
                                   target_id=f"usr_{i}", ip="192.0.2.7"), db=db)


def _rezip(blob: bytes, replace: dict[str, bytes] = {}, add: dict[str, bytes] = {},
           drop: tuple[str, ...] = ()) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(blob))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name in src.namelist():
            if name in drop:
                continue
            zf.writestr(name, replace.get(name, src.read(name)))
        for name, body in add.items():
            zf.writestr(name, body)
    return out.getvalue()


# ---- the bundle signs, carries residency, and verifies offline -------------------------------------

def test_the_evidence_bundle_signs_residency_and_verifies_offline(db, tmp_path):
    owner = _claimed(db)
    residency.set_residency(db, owner.ctx, region="EU ", note="Declared for the audit pack.")
    _some_events(db, owner)

    blob = audit_export.evidence_bundle(ORG, db=db, ctx=owner.ctx)
    report = audit_export.verify_bundle(blob)
    assert report["ok"] is True, report["errors"]
    assert report["org_id"] == ORG
    assert report["checks"]["signature"] == "ok"
    assert report["data_residency"]["region"] == "eu"          # normalised at set
    assert "does not move or fence data" in report["data_residency"]["disclosure"]
    assert report["kid"].startswith("evid-")
    assert report["event_count"] >= 4 and report["truncated"] is False

    zf = zipfile.ZipFile(io.BytesIO(blob))
    assert sorted(zf.namelist()) == ["audit.csv", "audit.json", "manifest.json", "manifest.sig"]
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["format"] == audit_export.EVIDENCE_FORMAT
    assert manifest["verification"]["ok"] is True
    assert manifest["signature"]["public_jwk"]["kty"] == "OKP"
    assert "d" not in manifest["signature"]["public_jwk"]       # never private material
    # the CSV holds the same events, one row each, under the stable columns
    lines = zf.read("audit.csv").decode().splitlines()
    assert lines[0] == ",".join(audit_export.CSV_COLUMNS)
    assert len(lines) == 1 + manifest["event_count"]

    # the export was recorded in the same transaction (no export without its record)
    exported = db.execute(text("SELECT count(*) FROM identity_security_events WHERE org_id = :o "
                               "AND event_type = 'audit.exported'"), {"o": ORG}).scalar()
    assert exported == 1

    # the CLI verifier reads a file, offline
    path = tmp_path / "bundle.zip"
    path.write_bytes(blob)
    assert audit_export.main(["verify", str(path)]) == 0

    # a second bundle is signed by the SAME org key (created once, then reused)
    blob2 = audit_export.evidence_bundle(ORG, db=db, ctx=owner.ctx)
    assert audit_export.verify_bundle(blob2)["kid"] == report["kid"]
    keys = db.execute(text("SELECT count(*) FROM identity_audit_evidence_keys WHERE org_id = :o "
                           "AND status = 'active'"), {"o": ORG}).scalar()
    assert keys == 1


def test_an_unset_residency_reads_none_and_the_bundle_says_so(db):
    owner = _claimed(db)
    _some_events(db, owner, n=1)
    assert residency.get_residency(db, ORG)["region"] is None
    report = audit_export.verify_bundle(audit_export.evidence_bundle(ORG, db=db, ctx=owner.ctx))
    assert report["ok"] is True, report["errors"]
    assert report["data_residency"]["region"] is None


# ---- every tamper turns the verifier red -------------------------------------------------------------

def test_every_tamper_is_caught(db, tmp_path):
    owner = _claimed(db)
    _some_events(db, owner)
    blob = audit_export.evidence_bundle(ORG, db=db, ctx=owner.ctx)
    zf = zipfile.ZipFile(io.BytesIO(blob))

    # 1. a changed payload byte: the checksum catches it
    body = zf.read("audit.csv").replace(b"user.updated", b"user.deleted", 1)
    report = audit_export.verify_bundle(_rezip(blob, replace={"audit.csv": body}))
    assert report["ok"] is False
    assert any("sha256" in e for e in report["errors"])

    # 2. a re-written manifest (same shape, one field changed): the signature catches it
    manifest = json.loads(zf.read("manifest.json"))
    manifest["event_count"] = 0
    forged = json.dumps(manifest, indent=1, ensure_ascii=False, sort_keys=True).encode()
    report = audit_export.verify_bundle(_rezip(blob, replace={"manifest.json": forged}))
    assert report["ok"] is False and report["checks"]["signature"] == "failed"

    # 3. a smuggled extra file: unlisted files are refused
    report = audit_export.verify_bundle(_rezip(blob, add={"EXTRA.txt": b"planted"}))
    assert report["ok"] is False
    assert any("unlisted" in e for e in report["errors"])

    # 4. a dropped event inside audit.json: count and checksum both break
    doc = json.loads(zf.read("audit.json"))
    doc["events"] = doc["events"][:-1]
    report = audit_export.verify_bundle(_rezip(blob, replace={
        "audit.json": json.dumps(doc, indent=1, default=str).encode()}))
    assert report["ok"] is False

    # 5. a missing payload file
    report = audit_export.verify_bundle(_rezip(blob, drop=("audit.json",)))
    assert report["ok"] is False
    assert any("missing" in e for e in report["errors"])

    # 6. not a zip at all, and a missing signature: refused with words, never an exception
    assert audit_export.verify_bundle(b"not a zip")["ok"] is False
    assert audit_export.verify_bundle(_rezip(blob, drop=("manifest.sig",)))["ok"] is False

    # ... and the CLI exits non-zero on a tampered file
    path = tmp_path / "tampered.zip"
    path.write_bytes(_rezip(blob, add={"EXTRA.txt": b"planted"}))
    assert audit_export.main(["verify", str(path)]) == 1


# ---- the CSV is formula-safe and the residency setting validates ------------------------------------

def test_csv_cells_cannot_execute_as_spreadsheet_formulas():
    import csv as _csv

    bundle = {"events": [{"id": 1, "org_id": ORG, "seq": 1, "ts": "2026-10-06T12:00:00+00:00",
                          "user_agent": "=cmd|' /C calc'!A0", "target_id": "+SUM(A1)",
                          "request_id": "@req", "details": {"k": "v"},
                          "event_type": "user.updated", "outcome": "success", "hash_alg": 1}]}
    text_ = audit_export.to_csv(bundle)
    cells = dict(zip(audit_export.CSV_COLUMNS,
                     next(_csv.reader(io.StringIO(text_.splitlines()[1])))))
    assert cells["user_agent"] == "'=cmd|' /C calc'!A0"
    assert cells["target_id"] == "'+SUM(A1)" and cells["request_id"] == "'@req"
    assert not any(c.startswith(("=", "+", "@", "\t", "\r")) for c in cells.values())


def test_residency_is_validated_audited_and_clearable(db):
    owner = _claimed(db)
    with pytest.raises(residency.ResidencyError):
        residency.set_residency(db, owner.ctx, region="EU West!")   # not a tag
    with pytest.raises(residency.ResidencyError):
        residency.set_residency(db, owner.ctx, region="x")          # too short

    out = residency.set_residency(db, owner.ctx, region="us-gov")
    assert out["region"] == "us-gov" and out["set_by"] == owner.principal_id
    changed = db.execute(text(
        "SELECT details FROM identity_security_events WHERE org_id = :o AND "
        "event_type = 'policy.changed' ORDER BY seq DESC LIMIT 1"), {"o": ORG}).scalar()
    assert changed["setting"] == "data_residency" and changed["to"] == "us-gov"

    cleared = residency.set_residency(db, owner.ctx, region=None)
    assert cleared["region"] is None
    changed = db.execute(text(
        "SELECT details FROM identity_security_events WHERE org_id = :o AND "
        "event_type = 'policy.changed' ORDER BY seq DESC LIMIT 1"), {"o": ORG}).scalar()
    assert changed["from"] == "us-gov" and changed["to"] is None


# ---- the routes: declared permissions, CSV and evidence over HTTP, residency GET/PUT ---------------

def _app(db, monkeypatch, ctx):
    from contextlib import contextmanager

    from fastapi import FastAPI

    from apps.api.app.routers import identity_enterprise

    @contextmanager
    def same_transaction():
        with db.begin_nested():
            yield db

    monkeypatch.setattr(identity_enterprise, "begin", same_transaction)
    monkeypatch.setattr(identity_enterprise, "_context", lambda request: ctx)
    app = FastAPI()
    app.include_router(identity_enterprise.build_identity_enterprise_router())
    return app


def test_every_route_is_declared_with_a_catalogue_permission():
    from fastapi.routing import APIRoute

    from apps.api.app.routers.identity_enterprise import build_identity_enterprise_router
    from boss_engine.identity import access_of
    from boss_engine.identity.permissions_gen import PERMISSION_META

    routes = [r for r in build_identity_enterprise_router().routes if isinstance(r, APIRoute)]
    assert len(routes) == 4
    for route in routes:
        access = access_of(route.endpoint)
        assert access is not None and access.permission in PERMISSION_META, route.path
        assert route.endpoint.__module__.rsplit(".", 1)[-1].startswith("identity")   # enforced


def test_the_routes_serve_csv_evidence_and_residency(db, monkeypatch):
    from fastapi.testclient import TestClient

    owner = _claimed(db)
    _some_events(db, owner, n=2)
    client = TestClient(_app(db, monkeypatch, owner.ctx))

    got = client.put("/v1/identity/org/residency", json={"region": "eu", "note": "declared"})
    assert got.status_code == 200 and got.json()["region"] == "eu"
    read = client.get("/v1/identity/org/residency").json()
    assert read["region"] == "eu" and read["disclosure"]
    assert client.put("/v1/identity/org/residency", json={"region": "Not A Tag"}).status_code == 422
    assert client.put("/v1/identity/org/residency", json={"region": 7}).status_code == 422

    csv_got = client.post("/v1/identity/audit/export/csv")
    assert csv_got.status_code == 200
    assert csv_got.headers["content-type"].startswith("text/csv")
    assert csv_got.text.splitlines()[0] == ",".join(audit_export.CSV_COLUMNS)
    assert client.post("/v1/identity/audit/export/csv", params={"since": "not-a-time"}).status_code == 422

    evidence = client.post("/v1/identity/audit/evidence")
    assert evidence.status_code == 200
    assert evidence.headers["content-type"] == "application/zip"
    report = audit_export.verify_bundle(evidence.content)
    assert report["ok"] is True, report["errors"]
    assert report["data_residency"]["region"] == "eu"
