"""The auditor export (SPEC J7, AT-25): one signed bundle for a date range.

    case-mgmt-audit_<since>_<until>.zip
      evidence-packs/<CASE>_v<N>.zip     every evidence pack built in the range (each self-verifying)
      audit/case-audit.json, .csv        the pack's audit log in the range, with its chain check
      boss/boss-audit-evidence.zip       the BOSS org's signed evidence bundle for the same range
                                         (Phase 1 audit export, identity/audit_export.py): it carries
                                         every case event mirrored as `pack.audit_event`, so the two
                                         logs can be reconciled by `pack_event_hash`
      config/overlay-versions.json       the overlay versions in force over the range
      controls/control-mapping.json      controls.yaml rendered with each control's evidence counts
      qa/qa-results.json                 the QA reviews in the range
      manifest.json + manifest.sig       SHA-256 of every file, Ed25519 signature (same recipe as
                                         the evidence pack and the BOSS bundle)
"""
from __future__ import annotations

import csv
import io
import json
import zipfile
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import controls as controls_mod
from . import evidence
from .audit import AuditSink, CaseAuditEvent, _norm, make_event, verify_chain
from .model import Actor

FORMAT = "case-mgmt-auditor-export/v1"
BOSS_BUNDLE = "boss/boss-audit-evidence.zip"
CSV_COLUMNS = ("at", "action", "object_type", "object_id", "actor", "actor_kind", "actor_role",
               "tenant", "reason", "request_id", "prev_hash", "hash")
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")   # the Phase 1 export's one CSV rule


def _cell(value: Any) -> str:
    text = "" if value is None else (json.dumps(_norm(value), sort_keys=True)
                                     if isinstance(value, (dict, list)) else str(_norm(value)))
    return "'" + text if text.startswith(_FORMULA_STARTS) else text


def audit_csv(events: Sequence[CaseAuditEvent]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for e in events:
        w.writerow([_cell(getattr(e, c)) for c in CSV_COLUMNS])
    return out.getvalue().encode("utf-8")


def _in_range(at: datetime, since: Optional[datetime], until: Optional[datetime]) -> bool:
    return (since is None or at >= since) and (until is None or at <= until)


def build_auditor_bundle(*, tenant: str, since: Optional[datetime], until: Optional[datetime],
                         packs: Iterable[evidence.EvidencePack],
                         audit_events: Sequence[CaseAuditEvent],
                         overlay_versions: Sequence[Mapping[str, Any]],
                         qa_results: Sequence[Mapping[str, Any]],
                         signer: evidence.Ed25519Signer, actor: Actor, at: datetime,
                         sink: AuditSink, boss_bundle: Optional[bytes] = None) -> bytes:
    """The bundle (zip bytes). `audit_events` is the pack's whole chain (it is verified whole,
    then cut to the range); `boss_bundle` is `identity.audit_export.evidence_bundle(...)` for the
    same org and range, produced by the caller in its transaction."""
    if actor.is_agent:
        raise PermissionError("an agent identity cannot export the audit bundle")
    if not (actor.has("auditor") or actor.has("mlro")):
        raise PermissionError("the auditor export is for the auditor or the MLRO")
    broken = verify_chain(list(audit_events))
    in_range = [e for e in audit_events if _in_range(e.at, since, until)]
    chosen = [p for p in packs if _in_range(p.built_at, since, until)]
    files: dict[str, bytes] = {}
    for p in chosen:
        files[f"evidence-packs/{p.filename}"] = p.zip_bytes
    files["audit/case-audit.json"] = json.dumps({
        "events": [_norm(e.body() | {"hash": e.hash}) for e in in_range],
        "chain": {"ok": broken is None, "first_break_index": broken,
                  "verified_events": len(audit_events)},
    }, indent=1, sort_keys=True, ensure_ascii=False).encode("utf-8")
    files["audit/case-audit.csv"] = audit_csv(in_range)
    files["config/overlay-versions.json"] = json.dumps(_norm(list(overlay_versions)), indent=1,
                                                       sort_keys=True).encode("utf-8")
    files["controls/control-mapping.json"] = json.dumps(
        {"controls": controls_mod.control_report(in_range)}, indent=1,
        sort_keys=True).encode("utf-8")
    files["qa/qa-results.json"] = json.dumps(_norm(list(qa_results)), indent=1,
                                             sort_keys=True).encode("utf-8")
    if boss_bundle is not None:
        files[BOSS_BUNDLE] = boss_bundle
    header = {"format": FORMAT, "tenant": tenant, "created_at": _norm(at),
              "period": {"since": _norm(since), "until": _norm(until)},
              "evidence_packs": [p.record() for p in chosen], "event_count": len(in_range),
              "chain_ok": broken is None}
    manifest_bytes, signature = evidence.signed_manifest(files, header, signer)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(files):
            zf.writestr(zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0)), files[name])
        zf.writestr(zipfile.ZipInfo(evidence.MANIFEST, date_time=(2000, 1, 1, 0, 0, 0)), manifest_bytes)
        zf.writestr(zipfile.ZipInfo(evidence.SIGNATURE, date_time=(2000, 1, 1, 0, 0, 0)), signature)
    sink.emit(make_event("export.audit_bundle", actor=actor, role="auditor" if actor.has("auditor")
                         else "mlro", tenant=tenant, object_type="export",
                         object_id=f"audit-{_norm(since)}-{_norm(until)}", at=at,
                         after={"count": len(in_range), "packs": len(chosen),
                                "state": "chain_ok" if broken is None else "chain_broken"}))
    return out.getvalue()


def verify_auditor_bundle(data: bytes) -> dict[str, Any]:
    """The outer manifest + signature, every nested evidence pack, and (when the engine is
    importable) the nested BOSS bundle with the Phase 1 verifier."""
    report = _verify_outer(data)
    zf = zipfile.ZipFile(io.BytesIO(data))
    nested: dict[str, Any] = {}
    for name in zf.namelist():
        if name.startswith("evidence-packs/"):
            r = evidence.verify_pack(zf.read(name))
            nested[name] = r["verdict"]
            if not r["ok"]:
                report["errors"].append(f"{name}: {r['verdict']}")
        elif name == BOSS_BUNDLE:
            try:
                from boss_engine.identity import audit_export
            except ImportError:
                nested[name] = "not checked (engine not importable)"
                continue
            r = audit_export.verify_bundle(zf.read(name))
            nested[name] = "valid" if r["ok"] else "invalid"
            if not r["ok"]:
                report["errors"].append(f"{name}: " + "; ".join(r["errors"]))
    report["nested"] = nested
    report["ok"] = not report["errors"]
    report["verdict"] = "valid" if report["ok"] else f"invalid: {report['errors'][0]}"
    return report


def _verify_outer(data: bytes) -> dict[str, Any]:
    """Manifest hashes + signature only (the evidence-pack verifier minus its content checks)."""
    import base64
    import hashlib

    errors: list[str] = []
    zf = zipfile.ZipFile(io.BytesIO(data))
    names = set(zf.namelist())
    manifest_bytes = zf.read(evidence.MANIFEST)
    manifest = json.loads(manifest_bytes)
    listed = manifest.get("files") or {}
    for name, meta in sorted(listed.items()):
        if name not in names:
            errors.append(f"{name} missing")
        elif hashlib.sha256(zf.read(name)).hexdigest() != meta.get("sha256"):
            errors.append(f"{name} hash mismatch")
    extra = sorted(names - set(listed) - {evidence.MANIFEST, evidence.SIGNATURE})
    if extra:
        errors.append(f"unlisted files: {extra}")
    sig = base64.b64decode(zf.read(evidence.SIGNATURE).strip())
    if not evidence._verify_signature((manifest.get("signature") or {}).get("public_jwk") or {},
                                      sig, manifest_bytes):
        errors.append("signature does not verify over manifest.json")
    return {"ok": not errors, "errors": errors, "checks": {"files": len(listed)}}
