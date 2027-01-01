"""Traceability report: chain, exports, signed bundle, adapters (no network)."""
import io
import json
import zipfile
from datetime import datetime, timezone

import pytest

from boss_engine.services.regulatory.attest.memory import InMemoryStore
from boss_engine.services.regulatory.attest.models import Attestation, Outcome
from boss_engine.services.regulatory.report import (
    build_report, sha256_manifest_signer, sign_report, to_csv, to_html, to_json, verify_bundle,
)
from boss_engine.services.regulatory.report.sign import BundleError

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


class Src:
    def obligations(self):
        return [{"id": "OB-2", "title": "<b>Keep records</b>"}, {"id": "OB-1", "title": "=cmd()"},
                {"id": "OB-3", "title": "Orphan"}]

    def controls_for(self, oid):
        return {"OB-1": [{"id": "C-1", "owner": "o1"}, {"id": "C-2", "owner": "o2"}],
                "OB-2": [{"id": "C-3", "owner": "o3"}]}.get(oid, [])

    def evidence_for(self, cid):
        return {"C-1": [{"ref": "pr#1", "kind": "code"}], "C-3": [{"ref": "pr#3"}]}.get(cid, [])


def store():
    s = InMemoryStore()
    s.add(Attestation("a1", "C-1", "2026-Q4", "o1", "ok", Outcome.ATTESTED, ("pr#1",), NOW))
    return s


def test_chain_statuses_and_order():
    rep = build_report(Src(), store(), generated_at=NOW)
    assert [r["obligation"]["id"] for r in rep["rows"]] == ["OB-1", "OB-2", "OB-3"]
    by = {r["obligation"]["id"]: r["status"] for r in rep["rows"]}
    assert by == {"OB-1": "no_evidence", "OB-2": "not_attested", "OB-3": "no_control"}
    assert rep["summary"]["obligations"] == 3


def test_complete_and_exception_statuses():
    s = store()
    s.add(Attestation("a3", "C-3", "2026-Q4", "o3", "ok", Outcome.ATTESTED, ("pr#3",), NOW))
    rep = build_report(Src(), s, generated_at=NOW)
    assert {r["obligation"]["id"]: r["status"] for r in rep["rows"]}["OB-2"] == "complete"
    s.add(Attestation("a4", "C-3", "2026-Q4", "o3", "bad", Outcome.EXCEPTION, (), NOW))
    rep = build_report(Src(), s, generated_at=NOW)
    assert {r["obligation"]["id"]: r["status"] for r in rep["rows"]}["OB-2"] == "exception"


def test_report_is_deterministic_and_json_roundtrips():
    a = to_json(build_report(Src(), store(), generated_at=NOW))
    b = to_json(build_report(Src(), store(), generated_at=NOW))
    assert a == b and json.loads(a)["format"] == "boss-regulatory-report/1"


def test_csv_is_formula_safe_and_html_escapes():
    rep = build_report(Src(), store(), generated_at=NOW)
    csv_text = to_csv(rep)
    assert "'=cmd()" in csv_text and csv_text.splitlines()[0].startswith("obligation_id,")
    page = to_html(rep)
    assert "<b>Keep records" not in page and "&lt;b&gt;Keep records" in page
    assert page.startswith("<!DOCTYPE html>") and "@media print" in page


def test_signed_bundle_verifies_and_detects_tampering():
    rep = build_report(Src(), store(), generated_at=NOW)
    data = sign_report(rep)
    assert sign_report(rep) == data   # reproducible
    assert verify_bundle(data)["obligations"] == 3
    z = zipfile.ZipFile(io.BytesIO(data))
    assert set(z.namelist()) == {"report.json", "report.csv", "report.html", "manifest.json",
                                 "manifest.sig"}

    def rewrite(**changes):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as w:
            for n in z.namelist():
                w.writestr(n, changes.get(n, z.read(n)))
            for n, b in changes.items():
                if n not in z.namelist():
                    w.writestr(n, b)
        return out.getvalue()

    with pytest.raises(BundleError) as e:
        verify_bundle(rewrite(**{"report.csv": b"x"}))
    assert e.value.code == "digest_mismatch"
    with pytest.raises(BundleError) as e:
        verify_bundle(rewrite(**{"extra.txt": b"x"}))
    assert e.value.code == "unlisted_file"
    with pytest.raises(BundleError) as e:
        verify_bundle(rewrite(**{"manifest.json": b"{}"}))
    assert e.value.code == "bad_signature"
    with pytest.raises(BundleError):
        verify_bundle(b"not a zip")


def test_sign_bundle_seam_accepts_another_signer():
    calls = []

    def signer(m):
        calls.append(m)
        return {"alg": "test-alg", "kid": "k1", "signature": "sig"}

    data = sign_report(build_report(Src(), store(), generated_at=NOW), signer)
    assert calls and json.loads(zipfile.ZipFile(io.BytesIO(data)).read("manifest.sig"))["kid"] == "k1"
    with pytest.raises(BundleError) as e:
        verify_bundle(data)
    assert e.value.code == "unknown_signature_alg"
    assert verify_bundle(data, lambda m, s: s["signature"] == "sig")
    assert sha256_manifest_signer(b"x")["alg"] == "sha256-manifest"


def test_adapters_bind_facilities():
    from boss_engine.services.regulatory.attest.adapters import OutboxNotifier, VigilTaskSink

    made = []
    sink = VigilTaskSink(lambda d: made.append(d) or f"vt_{len(made)}")
    assert sink.open_task(key="k", title="t", assignee="a", details={}) == "vt_1"
    assert sink.open_task(key="k", title="t", assignee="a", details={}) == "vt_1" and len(made) == 1

    class Conn:
        def execute(self, stmt, params):
            self.params = params

            class R:
                def first(self_):
                    return ("ntf_1",)
            return R()

    c = Conn()
    assert OutboxNotifier(c, "prj", "cp").notify(recipient="r", subject="s", body="b",
                                                 dedupe_key="d", urgency="high")
    assert c.params["u"] == "high" and c.params["k"] == "attestation"


def test_router_paths_and_event_types_registered():
    from apps.api.app.routers.regulatory import router
    from boss_engine.identity import audit

    paths = {r.path for r in router.routes}
    assert {"/v1/regulatory/attestations", "/v1/regulatory/attestations/due",
            "/v1/regulatory/attestations/sweep", "/v1/regulatory/report",
            "/v1/regulatory/report/bundle"} <= paths
    for ev in ("recorded", "exception", "exception_closed", "escalated"):
        assert f"regulatory.attestation.{ev}" in audit.EVENT_TYPES
    assert "regulatory.report.exported" in audit.EVENT_TYPES
