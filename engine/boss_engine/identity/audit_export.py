"""Audit exports beyond the JSON bundle (enterprise basics, P1): CSV, and the SIGNED EVIDENCE
BUNDLE with its offline verifier.

Builds ON `identity/audit.py`: every export here goes through `audit.export`, so the hash chain is
verified, the row cap is declared (`truncated`), and the `audit.exported` event is written in the
same transaction — there is no second export path that could skip the record. Everything in an
export was already redacted at write time (`audit.prepare`, IDENTITY.md §8.3): nothing here adds
secrets, and the scrub test (engine/tests/test_identity_audit_export_scrub.py) holds every format
to that as one class.

THE EVIDENCE BUNDLE (`boss-audit-evidence/1`) is a zip of these four files, plus any
`attachments/...` a caller adds (check_attachments: listed in the manifest with sha256 + size, so
the signature covers them and the verifier checks them like the rest):
    audit.json      the audit.export JSON bundle (events, chain verification, anchor, notice)
    audit.csv       the same events as CSV (one row per event, stable columns)
    manifest.json   org, period, counts, the org's data-residency setting, a sha256 + size for
                    audit.json and audit.csv, and the signing key (kid + PUBLIC JWK, Ed25519)
    manifest.sig    base64 Ed25519 signature over manifest.json's exact bytes

Signing key: one ACTIVE Ed25519 key per org in `identity_audit_evidence_keys`, private half in
the vault (kind signing_key) — its own table, never `identity_signing_keys`, so an evidence key
can never verify a run/actor token and vice versa. The key is created at the FIRST evidence
export: that export is an explicit, audited operator action (`audit.exported`), not a silent
side effect, and the bundle's manifest names the kid it was signed with. Recipients pin the
public JWK out of band (it is also embedded, so a bundle verifies offline).

THE VERIFIER (`verify_bundle`, also `python -m boss_engine.identity.audit_export verify x.zip`)
needs NO database and NO network: it checks the signature over manifest.json with the embedded
public key, every listed file's sha256 and size, that the zip holds nothing unlisted, that
audit.json agrees with the manifest (org, count), and re-computes the unkeyed (hash_alg 1) chain
links. Keyed links (hash_alg 2, HMAC under the org's chain key) are counted but can only be
re-verified where the chain key lives: `POST /v1/identity/audit/verify` on the install — the
bundle embeds that verification's result as of export time.

CSV cells that could be read as a spreadsheet formula (`=`, `+`, `-`, `@`, tab) are prefixed with
a single quote: an attacker-typed user_agent must not execute in Excel (one rule for every cell).
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
import re
from typing import Any, Mapping, Optional

from . import audit, jwks

EVIDENCE_FORMAT = "boss-audit-evidence/1"
AUDIT_JSON = "audit.json"
AUDIT_CSV = "audit.csv"
MANIFEST = "manifest.json"
SIGNATURE = "manifest.sig"
#: One row per event; the JSON bundle's event keys, in a stable order.
CSV_COLUMNS: tuple[str, ...] = ("id",) + audit.HASHED_FIELDS + ("prev_hash", "hash", "hash_alg")
#: Extra files a caller adds to the bundle (a pack's report, its own audit log) live under here.
ATTACHMENT_PREFIX = "attachments/"
ATTACHMENT_MAX_BYTES = 20 * 1024 * 1024
_ATTACHMENT_NAME = re.compile(r"^attachments/[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)*$")
#: A cell starting with one of these could execute as a formula in a spreadsheet.
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


class EvidenceError(Exception):
    """A bundle that could not be made or verified. `code` is safe to show."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


# ---- CSV -----------------------------------------------------------------------------------------

def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    else:
        text = str(value)
    if text.startswith(_FORMULA_STARTS):
        return "'" + text
    return text


def to_csv(bundle: dict[str, Any]) -> str:
    """The JSON bundle's events as CSV: CSV_COLUMNS, one row per event, formula-safe cells."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for event in bundle.get("events", []):
        writer.writerow([_cell(event.get(column)) for column in CSV_COLUMNS])
    return out.getvalue()


def export_csv(org_id: str, *, db: Any, ctx: Any = None, since: Optional[datetime] = None,
               until: Optional[datetime] = None, limit: int = 100_000) -> str:
    """CSV through the one export door (audit.export verifies the chain and records
    `audit.exported` in this transaction)."""
    return to_csv(audit.export(org_id, db=db, ctx=ctx, since=since, until=until, limit=limit))


# ---- the evidence signing key ----------------------------------------------------------------------

def _sql(statement: str):
    from sqlalchemy import text
    return text(statement)


def ensure_evidence_key(db: Any, org_id: str) -> dict[str, Any]:
    """The org's ACTIVE evidence key row, created on first use (an explicit export, audited by its
    `audit.exported` event; the manifest names the kid). Returns {kid, public_jwk, item_id}."""
    row = db.execute(_sql(
        "SELECT kid, public_jwk, private_vault_item_id FROM identity_audit_evidence_keys "
        "WHERE org_id = :o AND status = 'active' ORDER BY created_at DESC LIMIT 1"),
        {"o": org_id}).mappings().first()
    if row is not None:
        return {"kid": row["kid"], "public_jwk": dict(row["public_jwk"]),
                "item_id": row["private_vault_item_id"]}
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from . import vault
    from .ids import new_id

    db.execute(_sql("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"audit_evidence_{org_id}"})
    row = db.execute(_sql(
        "SELECT kid, public_jwk, private_vault_item_id FROM identity_audit_evidence_keys "
        "WHERE org_id = :o AND status = 'active' ORDER BY created_at DESC LIMIT 1"),
        {"o": org_id}).mappings().first()
    if row is not None:
        return {"kid": row["kid"], "public_jwk": dict(row["public_jwk"]),
                "item_id": row["private_vault_item_id"]}
    private = Ed25519PrivateKey.generate()
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode("ascii")
    item_id = vault.store(org_id=org_id, owner_principal_id=None, kind=vault.VaultItemKind.SIGNING_KEY,
                          provider="boss", secret=pem, db=db, connection_name="audit-evidence-key")
    kid = "evid-" + new_id("key")[4:20]
    public = jwks.public_jwk(private.public_key(), kid=kid)
    db.execute(_sql(
        "INSERT INTO identity_audit_evidence_keys (kid, org_id, alg, public_jwk, "
        "private_vault_item_id, status) VALUES (:kid, :o, 'EdDSA', CAST(:jwk AS JSONB), :item, 'active')"),
        {"kid": kid, "o": org_id, "jwk": json.dumps(public, sort_keys=True), "item": item_id})
    return {"kid": kid, "public_jwk": public, "item_id": item_id}


def _sign(db: Any, key: dict[str, Any], payload: bytes) -> bytes:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from . import vault

    pem = vault.read_secret(key["item_id"], db=db, kind=vault.VaultItemKind.SIGNING_KEY)
    private = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    if not isinstance(private, Ed25519PrivateKey):
        raise EvidenceError("bad_evidence_key", "the evidence key is not Ed25519")
    return private.sign(payload)


# ---- the bundle ----------------------------------------------------------------------------------

def check_attachments(attachments: Optional[Mapping[str, bytes]]) -> dict[str, bytes]:
    """The extra files a caller (a Solution Pack's report, its own audit log) asks the bundle to
    carry. Each is listed in the manifest with its sha256 and size, so the signature covers it and
    `verify_bundle` checks it like the core files. Names live under ATTACHMENT_PREFIX, are
    lowercase path segments (no `..`, no absolute path, no backslash) and never shadow a core file."""
    out: dict[str, bytes] = {}
    for name, body in (attachments or {}).items():
        if not isinstance(name, str) or not _ATTACHMENT_NAME.match(name) or ".." in name.split("/"):
            raise EvidenceError("bad_attachment_name",
                                f"an attachment name is {ATTACHMENT_PREFIX}<lowercase path>: {name!r}")
        if not isinstance(body, (bytes, bytearray)):
            raise EvidenceError("bad_attachment_body", f"{name}: an attachment is bytes")
        if len(body) > ATTACHMENT_MAX_BYTES:
            raise EvidenceError("attachment_too_large", f"{name}: over {ATTACHMENT_MAX_BYTES} bytes")
        out[name] = bytes(body)
    return out


def evidence_bundle(org_id: str, *, db: Any, ctx: Any = None, since: Optional[datetime] = None,
                    until: Optional[datetime] = None, limit: int = 100_000,
                    attachments: Optional[Mapping[str, bytes]] = None) -> bytes:
    """The signed evidence bundle (zip bytes). One transaction: the chain verification, the
    export's `audit.exported` record, the residency read and the signature commit together.
    `attachments` ({name: bytes}, see check_attachments) ride along, listed and signed."""
    from . import residency

    extra = check_attachments(attachments)
    key = ensure_evidence_key(db, org_id)
    bundle = audit.export(org_id, db=db, ctx=ctx, since=since, until=until, limit=limit)
    audit_json = json.dumps(bundle, indent=1, ensure_ascii=False, default=str).encode("utf-8")
    audit_csv = to_csv(bundle).encode("utf-8")
    where = residency.get_residency(db, org_id)
    manifest = {
        "format": EVIDENCE_FORMAT,
        "org_id": org_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "period": {"since": since.isoformat() if since else None,
                   "until": until.isoformat() if until else None},
        "event_count": len(bundle["events"]),
        "truncated": bundle["truncated"],
        "verification": bundle["verification"],
        "anchor": bundle["anchor"],
        "data_residency": {"region": where["region"], "note": where["note"],
                           "set_at": where["set_at"], "disclosure": where["disclosure"]},
        "files": {
            AUDIT_JSON: {"sha256": hashlib.sha256(audit_json).hexdigest(), "bytes": len(audit_json)},
            AUDIT_CSV: {"sha256": hashlib.sha256(audit_csv).hexdigest(), "bytes": len(audit_csv)},
            **{name: {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
               for name, body in sorted(extra.items())},
        },
        "attachments": sorted(extra),
        "signature": {"alg": "Ed25519", "kid": key["kid"], "public_jwk": key["public_jwk"],
                      "signs": MANIFEST},
    }
    manifest_bytes = json.dumps(manifest, indent=1, ensure_ascii=False, sort_keys=True).encode("utf-8")
    signature = base64.b64encode(_sign(db, key, manifest_bytes)) + b"\n"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(AUDIT_JSON, audit_json)
        zf.writestr(AUDIT_CSV, audit_csv)
        for name, body in sorted(extra.items()):
            zf.writestr(name, body)
        zf.writestr(MANIFEST, manifest_bytes)
        zf.writestr(SIGNATURE, signature)
    return out.getvalue()


# ---- the verifier (offline: no database, no network) -----------------------------------------------

def verify_bundle(data: Any) -> dict[str, Any]:
    """Verify an evidence bundle: `data` is zip bytes or a path. Returns a report
    {ok, org_id, kid, event_count, checks: {...}, errors: [...]}; it never raises on a bad
    bundle — every problem is a line in `errors` (and ok=False)."""
    errors: list[str] = []
    checks: dict[str, Any] = {}
    if isinstance(data, (bytes, bytearray)):
        blob = bytes(data)
    else:
        with open(data, "rb") as fh:  # noqa: PTH123 — a plain path on purpose (CLI)
            blob = fh.read()
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        return {"ok": False, "errors": ["not a zip file"], "checks": {}}
    names = set(zf.namelist())
    if MANIFEST not in names or SIGNATURE not in names:
        return {"ok": False, "errors": [f"missing {MANIFEST} or {SIGNATURE}"], "checks": {}}
    manifest_bytes = zf.read(MANIFEST)
    try:
        manifest = json.loads(manifest_bytes)
    except ValueError:
        return {"ok": False, "errors": [f"{MANIFEST} is not JSON"], "checks": {}}
    if manifest.get("format") != EVIDENCE_FORMAT:
        errors.append(f"unknown format {manifest.get('format')!r} (this verifier reads {EVIDENCE_FORMAT})")
    # 1. the signature over manifest.json's exact bytes, with the embedded PUBLIC key
    try:
        public = jwks.public_key_from_jwk((manifest.get("signature") or {}).get("public_jwk") or {})
        raw = base64.b64decode(zf.read(SIGNATURE).strip(), validate=True)
        public.verify(raw, manifest_bytes)
        checks["signature"] = "ok"
    except Exception:  # noqa: BLE001 — any failure is one verdict: not signed by this key
        errors.append("the signature does not verify over manifest.json with the embedded public key")
        checks["signature"] = "failed"
    # 2. every listed file: present, sha256 and size exact; nothing unlisted rides along
    listed = manifest.get("files") or {}
    for name, meta in listed.items():
        if name not in names:
            errors.append(f"listed file {name} is missing")
            continue
        body = zf.read(name)
        if hashlib.sha256(body).hexdigest() != (meta or {}).get("sha256"):
            errors.append(f"{name}: sha256 does not match the manifest")
        if len(body) != (meta or {}).get("bytes"):
            errors.append(f"{name}: size does not match the manifest")
    extra = names - set(listed) - {MANIFEST, SIGNATURE}
    if extra:
        errors.append(f"unlisted files in the bundle: {sorted(extra)}")
    checks["files"] = {"listed": len(listed), "extra": len(extra)}
    # 3. audit.json agrees with the manifest, and the unkeyed chain links re-compute
    if AUDIT_JSON in names:
        try:
            audit_doc = json.loads(zf.read(AUDIT_JSON))
        except ValueError:
            audit_doc = None
            errors.append(f"{AUDIT_JSON} is not JSON")
        if isinstance(audit_doc, dict):
            events = audit_doc.get("events") or []
            if audit_doc.get("org_id") != manifest.get("org_id"):
                errors.append("org_id differs between audit.json and the manifest")
            if len(events) != manifest.get("event_count"):
                errors.append(f"event count {len(events)} differs from the manifest's "
                              f"{manifest.get('event_count')}")
            checks["chain"] = _check_chain(events, errors)
    ok = not errors
    return {"ok": ok, "org_id": manifest.get("org_id"),
            "kid": (manifest.get("signature") or {}).get("kid"),
            "event_count": manifest.get("event_count"), "truncated": manifest.get("truncated"),
            "data_residency": manifest.get("data_residency"), "checks": checks, "errors": errors}


def _check_chain(events: list[dict[str, Any]], errors: list[str]) -> dict[str, Any]:
    """Seq strictly increasing; each row's prev_hash is the row before it; hash_alg-1 links
    re-computed (alg 2 is keyed: re-verified only where the chain key lives)."""
    checked = skipped_keyed = 0
    prev_seq: Optional[int] = None
    prev_hash: Optional[str] = None
    for row in events:
        seq = row.get("seq")
        if prev_seq is not None and (not isinstance(seq, int) or seq <= prev_seq):
            errors.append(f"seq {seq!r} does not increase after {prev_seq}")
            break
        if prev_hash is not None and row.get("prev_hash") != prev_hash:
            errors.append(f"seq {seq}: prev_hash does not name the row before it")
            break
        alg = int(row.get("hash_alg") or 1)
        if alg == 1 and row.get("prev_hash"):
            try:
                stored = dict(row, ts=datetime.fromisoformat(row["ts"]))
                digest = audit.chain_hash(bytes.fromhex(row["prev_hash"]), stored, alg=1)
                if digest.hex() != row.get("hash"):
                    errors.append(f"seq {seq}: the hash does not re-compute")
                    break
                checked += 1
            except (KeyError, TypeError, ValueError):
                errors.append(f"seq {seq}: the row cannot be hashed")
                break
        elif alg != 1:
            skipped_keyed += 1
        prev_seq, prev_hash = seq if isinstance(seq, int) else prev_seq, row.get("hash")
    return {"events": len(events), "recomputed": checked, "keyed_skipped": skipped_keyed,
            "keyed_note": ("hash_alg 2 links are HMAC under the org's chain key: re-verify them on "
                           "the install (POST /v1/identity/audit/verify)" if skipped_keyed else None)}


def main(argv: Optional[list[str]] = None) -> int:
    """`python -m boss_engine.identity.audit_export verify bundle.zip` — offline, no database."""
    import argparse

    parser = argparse.ArgumentParser(prog="boss_engine.identity.audit_export",
                                     description="Verify a BOSS audit evidence bundle offline.")
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verify", help="verify a bundle zip (signature, checksums, chain)")
    v.add_argument("bundle", help="path to the evidence bundle zip")
    args = parser.parse_args(argv)
    report = verify_bundle(args.bundle)
    print(json.dumps(report, indent=1, ensure_ascii=False, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":  # pragma: no cover — the CLI entry
    raise SystemExit(main())
