"""The case evidence pack (SPEC §7.2): one zip an auditor can read and verify offline.

    CASE-2026-0042_v1.zip
      evidence.pdf     for people: the 14 sections of SPEC §7.2, in order
      evidence.json    for machines: the same content, schema `case-evidence-pack/v1`
                       (packs/case-management/schemas/case-evidence-pack.v1.json)
      attachments/     the original files, each re-hashed against the SHA-256 recorded at upload
      manifest.json    SHA-256 + size of every file above, and the signing key (kid + public JWK)
      manifest.sig     base64 Ed25519 signature over manifest.json's exact bytes

The manifest/signature split is the Phase 1 evidence bundle's (identity/audit_export.py,
`boss-audit-evidence/1`), so one verification recipe covers both. The cover page shows the
evidence.json SHA-256 (the content hash the manifest also lists): a file cannot carry the hash of
the manifest that hashes it.

IMMUTABLE AND VERSIONED: a build is a pure function of the case snapshot, so it is reproducible
byte for byte (the PDF is written with reportlab's invariant mode). A reopen never rewrites a
pack: the next closure builds version N+1, and the old record gets `superseded_by`.

THE VERIFIER (`verify_pack`, CLI `boss-evidence verify <zip>`) needs no database and no network.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import zipfile
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import pdf
from .audit import AuditSink, CaseAuditEvent, _norm, make_event
from .decisions import Decision
from .model import Actor, CaseFacts
from .sar import SarReport

FORMAT = "case-evidence-pack/v1"
MANIFEST_FORMAT = "case-evidence-manifest/v1"
EVIDENCE_JSON = "evidence.json"
EVIDENCE_PDF = "evidence.pdf"
MANIFEST = "manifest.json"
SIGNATURE = "manifest.sig"
SCHEMA_PATH = Path(__file__).resolve().parents[3] / "schemas" / "case-evidence-pack.v1.json"

#: SPEC §7.2, the PDF's sections in order (AT-17 checks all 14).
SECTIONS = (
    "1. Cover", "2. Summary", "3. Timeline", "4. Subject profile", "5. Flagged transactions",
    "6. Linked entities", "7. Screening", "8. Narrative", "9. Decision record",
    "10. SAR summary", "11. Notes", "12. Attachments", "13. Audit log extract",
    "14. Configuration in force",
)


# ---- signing (Ed25519; the key is the pack's, loaded from the vault by name) ----------------------

def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(frozen=True)
class Ed25519Signer:
    kid: str
    key_ref: str                 # the vault name the private key is stored under
    private_key: Any             # cryptography Ed25519PrivateKey

    @classmethod
    def generate(cls, *, kid: str, key_ref: str = "vault:case-mgmt-aml/evidence-signing-key"
                 ) -> "Ed25519Signer":
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        return cls(kid=kid, key_ref=key_ref, private_key=Ed25519PrivateKey.generate())

    @classmethod
    def from_pem(cls, pem: bytes, *, kid: str, key_ref: str) -> "Ed25519Signer":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("the evidence signing key must be Ed25519")
        return cls(kid=kid, key_ref=key_ref, private_key=key)

    def public_jwk(self) -> dict[str, str]:
        from cryptography.hazmat.primitives import serialization
        raw = self.private_key.public_key().public_bytes(serialization.Encoding.Raw,
                                                         serialization.PublicFormat.Raw)
        return {"kty": "OKP", "crv": "Ed25519", "x": _b64url(raw), "kid": self.kid}

    def sign(self, payload: bytes) -> bytes:
        return self.private_key.sign(payload)


def _verify_signature(jwk: Mapping[str, Any], signature: bytes, payload: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519":
            return False
        Ed25519PublicKey.from_public_bytes(_b64url_decode(str(jwk["x"]))).verify(signature, payload)
        return True
    except (InvalidSignature, KeyError, ValueError, TypeError):
        return False


def signed_manifest(files: Mapping[str, bytes], header: Mapping[str, Any],
                    signer: Ed25519Signer) -> tuple[bytes, bytes]:
    """(manifest.json bytes, manifest.sig bytes) over `files`; shared by the auditor export."""
    manifest = dict(header)
    manifest["files"] = {name: {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
                         for name, body in sorted(files.items())}
    manifest["signature"] = {"alg": "Ed25519", "kid": signer.kid, "key_ref": signer.key_ref,
                             "public_jwk": signer.public_jwk(), "signs": MANIFEST}
    manifest_bytes = json.dumps(manifest, indent=1, sort_keys=True,
                                ensure_ascii=False).encode("utf-8")
    return manifest_bytes, base64.b64encode(signer.sign(manifest_bytes)) + b"\n"


# ---- the content ---------------------------------------------------------------------------------

def _authorship(facts: CaseFacts) -> Optional[str]:
    n = facts.narrative
    if n is None:
        return None
    ai = n.produced_by.startswith("agent:")
    if ai and n.editors:
        return "ai_draft_edited_by_people"
    if ai:
        return "ai_draft_accepted" if n.accepted_by else "ai_draft_not_reviewed"
    return "human"


def _attachment_path(a: Any) -> str:
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in a.filename)[:120] or "file"
    return f"attachments/{a.attachment_id}_{safe}"


def evidence_content(facts: CaseFacts, *, version: int, built_at: datetime,
                     decisions: Sequence[Decision], sar: Optional[SarReport],
                     audit_events: Sequence[CaseAuditEvent], org: Mapping[str, Any],
                     outcome: Optional[str], variant: str = "standard") -> dict[str, Any]:
    """evidence.json's document (schema case-evidence-pack/v1). `variant='mlro'` includes
    `mlro_only` notes (SPEC §7.2.11); the standard variant never does."""
    notes = [n for n in facts.notes if n.visibility == "team" or variant == "mlro"]
    nodes = sorted({str(e.get(k)) for e in facts.graph_edges for k in ("source", "target")}
                   | set(facts.subject_customer_ids))
    narrative = facts.narrative
    return _norm({
        "format": FORMAT,
        "variant": variant,
        "cover": {"case_id": facts.case_id, "outcome": outcome, "version": version,
                  "built_at": built_at, "opened_at": facts.opened_at,
                  "org": org.get("name", "")},
        "summary": {"case_type": facts.case_type, "subject_customer_ids": list(facts.subject_customer_ids),
                    "typology_ids": list(facts.typology_ids), "exposure_amount": facts.exposure_amount,
                    "currency": facts.currency, "risk_band": facts.risk_band,
                    "priority": facts.priority, "linked_alert_ids": list(facts.linked_alert_ids)},
        "timeline": [{"at": s.at, "from": s.from_state, "to": s.to_state, "actor": s.actor,
                      "action": s.action} for s in facts.timeline],
        "subject_profile": dict(facts.kyc_snapshot),
        "transactions": [{"txn_id": t.txn_id, "account_id": t.account_id, "booked_at": t.booked_at,
                          "amount": t.amount, "currency": t.currency, "direction": t.direction,
                          "channel": t.channel, "counterparty_id": t.counterparty_id,
                          "country": t.country, "flagged": t.flagged}
                         for t in facts.transactions],
        "graph": {"nodes": nodes, "edges": [dict(e) for e in facts.graph_edges]},
        "screening": [{"hit_id": h.hit_id, "list_name": h.list_name, "match_score": h.match_score,
                       "subject_ref": h.subject_ref, "disposition": h.disposition,
                       "disposition_reason": h.disposition_reason,
                       "dispositioned_by": h.dispositioned_by} for h in facts.screening_hits],
        "narrative": None if narrative is None else {
            "version": narrative.version, "body": narrative.body,
            "citations": [dict(c) for c in narrative.citations],
            "produced_by": narrative.produced_by, "model_id": narrative.model_id,
            "prompt_hash": narrative.prompt_hash, "editors": sorted(narrative.editors),
            "accepted_by": narrative.accepted_by, "authorship": _authorship(facts)},
        "decisions": [d.as_record() for d in decisions],
        "sar": sar.summary() if sar is not None else None,
        "notes": [{"note_id": n.note_id, "author": n.author, "at": n.at, "visibility": n.visibility,
                   "body": n.body} for n in notes],
        "attachments": [{"attachment_id": a.attachment_id, "filename": a.filename, "mime": a.mime,
                         "size": a.size, "sha256": a.sha256, "data_class": a.data_class,
                         "uploaded_by": a.uploaded_by, "path": _attachment_path(a)}
                        for a in facts.attachments],
        "audit_extract": [{"action": e.action, "at": e.at, "actor": e.actor,
                           "actor_role": e.actor_role, "object_type": e.object_type,
                           "object_id": e.object_id, "hash": e.hash, "prev_hash": e.prev_hash}
                          for e in audit_events],
        "config": {"overlay_version": facts.config_version, "overlay_hash": facts.config_hash},
    })


def render_pdf(doc_json: Mapping[str, Any], *, content_sha256: str, footer: str) -> bytes:
    d = pdf.Doc(f"Evidence pack {doc_json['cover']['case_id']} v{doc_json['cover']['version']}",
                footer=footer)
    c, s = doc_json["cover"], doc_json["summary"]
    d.h1(SECTIONS[0])
    d.kv([("Case", c["case_id"]), ("Outcome", c["outcome"]), ("Version", c["version"]),
          ("Opened", c["opened_at"]), ("Built", c["built_at"]), ("Institution", c["org"]),
          ("Variant", doc_json["variant"]), ("Content hash (evidence.json SHA-256)", content_sha256)])
    d.h2(SECTIONS[1])
    d.kv([("Type", s["case_type"]), ("Subjects", ", ".join(s["subject_customer_ids"])),
          ("Typologies", ", ".join(s["typology_ids"])), ("Exposure", f"{s['exposure_amount']} {s['currency']}"),
          ("Risk band", s["risk_band"]), ("Priority", s["priority"]),
          ("Linked alerts", ", ".join(s["linked_alert_ids"]))])
    d.h2(SECTIONS[2])
    d.table([(t["at"], t["from"] or "", t["to"], t["action"], t["actor"]) for t in doc_json["timeline"]],
            header=("At", "From", "To", "Action", "Actor"))
    d.h2(SECTIONS[3])
    d.kv([(k, v) for k, v in sorted(doc_json["subject_profile"].items())] or [("KYC", "(none)")])
    d.h2(SECTIONS[4])
    d.table([(t["txn_id"], t["booked_at"], t["amount"], t["currency"], t["direction"], t["channel"],
              t["counterparty_id"] or "") for t in doc_json["transactions"] if t["flagged"]],
            header=("Txn", "Booked", "Amount", "Ccy", "Dir", "Channel", "Counterparty"))
    d.h2(SECTIONS[5])
    d.graph(doc_json["graph"]["nodes"], doc_json["graph"]["edges"])
    d.table([(e.get("id", ""), e.get("source", ""), e.get("kind", ""), e.get("target", ""))
             for e in doc_json["graph"]["edges"]], header=("Edge", "From", "Kind", "To"))
    d.h2(SECTIONS[6])
    d.table([(h["hit_id"], h["list_name"], h["match_score"], h["subject_ref"] or "", h["disposition"],
              h["disposition_reason"] or "", h["dispositioned_by"] or "") for h in doc_json["screening"]],
            header=("Hit", "List", "Score", "Subject", "Disposition", "Reason", "By"))
    d.h2(SECTIONS[7])
    n = doc_json["narrative"]
    if n:
        d.p(f"Version {n['version']}. Authorship: {n['authorship']}. Produced by {n['produced_by']}"
            + (f" (model {n['model_id']}, prompt {n['prompt_hash']})" if n["model_id"] else "")
            + (f". Edited by {', '.join(n['editors'])}" if n["editors"] else "")
            + (f". Accepted by {n['accepted_by']}" if n["accepted_by"] else ""), small=True)
        d.p(n["body"])
        for cite in n["citations"]:
            d.p(f"[{cite.get('n')}] {cite.get('source_type')}:{cite.get('source_id')} "
                f"{cite.get('excerpt', '')}", small=True)
    else:
        d.p("(no narrative)")
    d.h2(SECTIONS[8])
    for dec in doc_json["decisions"]:
        d.kv([("Decision", dec["decision_id"]), ("Kind", dec["kind"]), ("Outcome", dec["proposed_outcome"]),
              ("Reason code", dec["reason_code"]), ("Maker", dec["maker_id"]),
              ("Makers (incl. narrative editors)", ", ".join(dec["makers"])),
              ("Required tier", dec["required_tier"]), ("Limit rule applied", dec["limit_rule"]),
              ("State", dec["state"])])
        d.table([(a["tier"], a["approver_id"], a["verdict"], a["at"], a["comment"] or "",
                  "yes" if a["within_limit"] else "no (routed)") for a in dec["approvals"]],
                header=("Tier", "Approver", "Verdict", "At", "Comment", "Within limit"))
    d.h2(SECTIONS[9])
    sar = doc_json["sar"]
    d.kv([("SAR", sar["sar_id"]), ("State", sar["state"]), ("External reference", sar["external_ref"]),
          ("Filed at", sar["filed_at"])] if sar else [("SAR", "none")])
    d.h2(SECTIONS[10])
    d.table([(x["at"], x["author"], x["visibility"], x["body"]) for x in doc_json["notes"]],
            header=("At", "Author", "Visibility", "Note"))
    d.h2(SECTIONS[11])
    d.table([(a["attachment_id"], a["filename"], a["data_class"], a["size"], a["sha256"])
             for a in doc_json["attachments"]], header=("Id", "File", "Class", "Bytes", "SHA-256"))
    d.h2(SECTIONS[12])
    d.table([(e["at"], e["action"], e["actor"], e["actor_role"] or "", e["hash"][:16])
             for e in doc_json["audit_extract"]], header=("At", "Event", "Actor", "Role", "Hash"))
    d.h2(SECTIONS[13])
    d.kv([("Overlay version", doc_json["config"]["overlay_version"]),
          ("Overlay hash", doc_json["config"]["overlay_hash"])])
    return d.render()


# ---- build -------------------------------------------------------------------------------------

@dataclass(frozen=True)
class EvidencePack:
    pack_id: str
    case_id: str
    version: int
    built_at: datetime
    filename: str
    manifest_sha256: str
    kid: str
    zip_bytes: bytes
    superseded_by: Optional[str] = None

    def record(self) -> dict[str, Any]:
        return {"pack_id": self.pack_id, "case_id": self.case_id, "version": self.version,
                "built_at": self.built_at.isoformat(), "filename": self.filename,
                "manifest_sha256": self.manifest_sha256, "kid": self.kid,
                "superseded_by": self.superseded_by}


def build_evidence_pack(facts: CaseFacts, *, decisions: Sequence[Decision],
                        sar: Optional[SarReport], audit_events: Sequence[CaseAuditEvent],
                        org: Mapping[str, Any], signer: Ed25519Signer, built_at: datetime,
                        actor: Actor, sink: AuditSink, outcome: Optional[str],
                        previous: Iterable[EvidencePack] = (), variant: str = "standard",
                        footer: str = "Confidential: internal use") -> EvidencePack:
    """Build version N+1 (N = the highest previous version). Each attachment must carry its
    content, and its SHA-256 must still match the hash recorded at upload: a file that changed in
    storage fails the build instead of entering the record."""
    version = max((p.version for p in previous), default=0) + 1
    files: dict[str, bytes] = {}
    for a in facts.attachments:
        if a.content is None:
            raise ValueError(f"attachment {a.attachment_id}: content is required to build the pack")
        if hashlib.sha256(a.content).hexdigest() != a.sha256:
            raise ValueError(f"attachment {a.attachment_id}: content no longer matches its "
                             "upload hash")
        files[_attachment_path(a)] = a.content
    content = evidence_content(facts, version=version, built_at=built_at, decisions=decisions,
                               sar=sar, audit_events=audit_events, org=org, outcome=outcome,
                               variant=variant)
    evidence_json = json.dumps(content, indent=1, sort_keys=True, ensure_ascii=False).encode("utf-8")
    files[EVIDENCE_JSON] = evidence_json
    files[EVIDENCE_PDF] = render_pdf(content, content_sha256=hashlib.sha256(evidence_json).hexdigest(),
                                     footer=footer)
    header = {"format": MANIFEST_FORMAT, "content_format": FORMAT, "case_id": facts.case_id,
              "version": version, "variant": variant, "built_at": _norm(built_at)}
    manifest_bytes, signature = signed_manifest(files, header, signer)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, files[name])
        for name, body in ((MANIFEST, manifest_bytes), (SIGNATURE, signature)):
            info = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, body)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    suffix = "" if variant == "standard" else f"_{variant}"
    pack = EvidencePack(pack_id=f"EVP-{facts.case_id}-v{version}{suffix}", case_id=facts.case_id,
                        version=version, built_at=built_at,
                        filename=f"{facts.case_id}_v{version}{suffix}.zip",
                        manifest_sha256=manifest_sha, kid=signer.kid, zip_bytes=out.getvalue())
    sink.emit(make_event("evidence_pack.built", actor=actor, role="system"
                         if actor.kind.value == "system" else None, tenant=facts.tenant_id,
                         object_type="evidence_pack", object_id=pack.pack_id, at=built_at,
                         after={"case_id": facts.case_id, "pack_id": pack.pack_id,
                                "version": version, "manifest_sha256": manifest_sha}))
    return pack


def supersede(old: EvidencePack, new: EvidencePack) -> EvidencePack:
    """The old record after a reclosure: kept, pointing at its successor (never deleted)."""
    if new.case_id != old.case_id or new.version <= old.version:
        raise ValueError("a pack is superseded only by a later version of the same case")
    return replace(old, superseded_by=new.pack_id)


# ---- verify (offline) ------------------------------------------------------------------------------

def _schema_errors(doc: Any) -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    try:
        import jsonschema
    except ImportError:  # the offline CLI without jsonschema: required keys only
        missing = [k for k in schema.get("required", []) if not isinstance(doc, dict) or k not in doc]
        return [f"evidence.json: missing {k}" for k in missing]
    validator = jsonschema.Draft202012Validator(schema)
    return [f"evidence.json: {'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}"
            for e in validator.iter_errors(doc)][:20]


def verify_pack(data: Any) -> dict[str, Any]:
    """{ok, verdict, errors, checks}. Never raises on a bad pack: each problem is one line.
    verdict is "valid" or "invalid: <first problem>" (AT-18: "invalid: evidence.json hash
    mismatch")."""
    blob = bytes(data) if isinstance(data, (bytes, bytearray)) else Path(data).read_bytes()
    errors: list[str] = []
    checks: dict[str, Any] = {}

    def done() -> dict[str, Any]:
        return {"ok": not errors, "verdict": "valid" if not errors else f"invalid: {errors[0]}",
                "errors": errors, "checks": checks}

    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        errors.append("not a zip file")
        return done()
    names = set(zf.namelist())
    if MANIFEST not in names or SIGNATURE not in names:
        errors.append(f"missing {MANIFEST} or {SIGNATURE}")
        return done()
    manifest_bytes = zf.read(MANIFEST)
    try:
        manifest = json.loads(manifest_bytes)
    except ValueError:
        errors.append(f"{MANIFEST} is not JSON")
        return done()
    # 1. every listed file: present, hash and size exact; nothing unlisted
    listed = manifest.get("files") or {}
    for name, meta in sorted(listed.items()):
        if name not in names:
            errors.append(f"{name} missing")
            continue
        body = zf.read(name)
        if hashlib.sha256(body).hexdigest() != (meta or {}).get("sha256"):
            errors.append(f"{name} hash mismatch")
        elif len(body) != (meta or {}).get("bytes"):
            errors.append(f"{name} size mismatch")
    extra = sorted(names - set(listed) - {MANIFEST, SIGNATURE})
    if extra:
        errors.append(f"unlisted files: {extra}")
    for required in (EVIDENCE_JSON, EVIDENCE_PDF):
        if required not in listed:
            errors.append(f"{required} not in the manifest")
    checks["files"] = {"listed": len(listed), "extra": len(extra)}
    # 2. the signature over manifest.json's exact bytes, with the embedded public key
    sig_meta = manifest.get("signature") or {}
    try:
        raw_sig = base64.b64decode(zf.read(SIGNATURE).strip(), validate=True)
    except ValueError:
        raw_sig = b""
    if _verify_signature(sig_meta.get("public_jwk") or {}, raw_sig, manifest_bytes):
        checks["signature"] = {"ok": True, "kid": sig_meta.get("kid")}
    else:
        checks["signature"] = {"ok": False}
        errors.append("signature does not verify over manifest.json")
    # 3. evidence.json: the schema, the manifest agrees, attachments match their upload hashes
    if EVIDENCE_JSON in names:
        try:
            doc = json.loads(zf.read(EVIDENCE_JSON))
        except ValueError:
            doc = None
            errors.append("evidence.json is not JSON")
        if doc is not None:
            schema_problems = _schema_errors(doc)
            errors += schema_problems
            checks["schema"] = "ok" if not schema_problems else "failed"
            cover = doc.get("cover") or {} if isinstance(doc, dict) else {}
            if cover.get("case_id") != manifest.get("case_id") or \
                    cover.get("version") != manifest.get("version"):
                errors.append("evidence.json case/version differ from the manifest")
            for a in (doc.get("attachments") or []) if isinstance(doc, dict) else []:
                meta = listed.get(a.get("path")) or {}
                if meta.get("sha256") != a.get("sha256"):
                    errors.append(f"attachment {a.get('attachment_id')} does not match its upload hash")
    return done()


def verified_event(pack_id: str, case_id: str, report: Mapping[str, Any], *, actor: Actor,
                   tenant: str, at: datetime, sink: AuditSink) -> None:
    """`evidence_pack.verified` for a verification run through the UI."""
    sink.emit(make_event("evidence_pack.verified", actor=actor, role=None, tenant=tenant,
                         object_type="evidence_pack", object_id=pack_id, at=at,
                         after={"case_id": case_id, "pack_id": pack_id,
                                "state": "valid" if report.get("ok") else "invalid"}))


def main(argv: Optional[list[str]] = None) -> int:
    """`boss-evidence verify <zip>`: offline, no database, no network. Exit 0 only when valid."""
    import argparse
    parser = argparse.ArgumentParser(prog="boss-evidence",
                                     description="Verify a case evidence pack offline.")
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verify", help="verify an evidence pack zip")
    v.add_argument("pack")
    args = parser.parse_args(argv)
    report = verify_pack(args.pack)
    print(report["verdict"])
    for line in report["errors"][1:]:
        print(f"  also: {line}", file=sys.stderr)
    return 0 if report["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
