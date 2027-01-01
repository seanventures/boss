"""Signed export of a report.

The audit export's signed evidence bundle (`boss-audit-evidence/1`, Ed25519 over manifest.json,
PR #667) is not on main yet, so this module owns one narrow seam: a `sign_bundle` callable

    sign_bundle(manifest_bytes: bytes) -> {"alg": str, "kid": str | None, "signature": str}

and defaults to a SHA-256 manifest digest (integrity, not authenticity). When #667 lands, pass a
callable that signs with the org's evidence key (`audit_export._sign`): the bundle layout is the
same four-part shape (data files, manifest.json, manifest.sig) so the same verifier shape applies.
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from typing import Any, Callable

from .export import to_csv, to_html, to_json

BUNDLE_FORMAT = "boss-regulatory-report-bundle/1"
MANIFEST, SIGNATURE = "manifest.json", "manifest.sig"
SignBundle = Callable[[bytes], dict[str, Any]]


class BundleError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def sha256_manifest_signer(manifest_bytes: bytes) -> dict[str, Any]:
    return {"alg": "sha256-manifest", "kid": None,
            "signature": hashlib.sha256(manifest_bytes).hexdigest()}


def sign_report(report: dict[str, Any], sign_bundle: SignBundle = sha256_manifest_signer) -> bytes:
    """A zip: report.json, report.csv, report.html, manifest.json, manifest.sig."""
    files = {"report.json": to_json(report).encode(), "report.csv": to_csv(report).encode(),
             "report.html": to_html(report).encode()}
    manifest = {"format": BUNDLE_FORMAT, "generated_at": report["generated_at"],
                "obligations": report["summary"]["obligations"],
                "files": [{"name": n, "sha256": hashlib.sha256(b).hexdigest(), "size": len(b)}
                          for n, b in sorted(files.items())]}
    mbytes = json.dumps(manifest, sort_keys=True, indent=2).encode()
    sig = sign_bundle(mbytes)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, b in sorted(files.items()):
            z.writestr(zipfile.ZipInfo(n, (1980, 1, 1, 0, 0, 0)), b)
        z.writestr(zipfile.ZipInfo(MANIFEST, (1980, 1, 1, 0, 0, 0)), mbytes)
        z.writestr(zipfile.ZipInfo(SIGNATURE, (1980, 1, 1, 0, 0, 0)),
                   json.dumps(sig, sort_keys=True).encode())
    return buf.getvalue()


def verify_bundle(data: bytes, verify_signature: Callable[[bytes, dict[str, Any]], bool] | None = None
                  ) -> dict[str, Any]:
    """Offline check: signature over manifest.json, every listed file's sha256 and size, and no
    unlisted file. Default signature check handles `sha256-manifest`. Returns the manifest."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = set(z.namelist())
        mbytes = z.read(MANIFEST)
        sig = json.loads(z.read(SIGNATURE))
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise BundleError("malformed") from exc
    if verify_signature is None:
        if sig.get("alg") != "sha256-manifest":
            raise BundleError("unknown_signature_alg")
        ok = sig.get("signature") == hashlib.sha256(mbytes).hexdigest()
    else:
        ok = verify_signature(mbytes, sig)
    if not ok:
        raise BundleError("bad_signature")
    manifest = json.loads(mbytes)
    listed = {f["name"] for f in manifest["files"]}
    if names - listed - {MANIFEST, SIGNATURE}:
        raise BundleError("unlisted_file")
    for f in manifest["files"]:
        if f["name"] not in names:
            raise BundleError("missing_file")
        b = z.read(f["name"])
        if len(b) != f["size"] or hashlib.sha256(b).hexdigest() != f["sha256"]:
            raise BundleError("digest_mismatch")
    return manifest


__all__ = ["BundleError", "SignBundle", "sha256_manifest_signer", "sign_report", "verify_bundle"]
