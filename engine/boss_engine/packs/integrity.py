"""Pack integrity: a content checksum over the manifest, plus an optional signature.

The checksum is SHA-256 over the manifest's canonical JSON (every key but `integrity`, sorted
keys, compact separators, UTF-8), written as `integrity.checksum: "sha256:<hex>"`. A manifest
whose content does not match its checksum is refused with a clear error — tampered or
corrupted, it never installs.

The optional signature is HMAC-SHA256 over the checksum string, keyed by a secret the
publisher and the install share out of band (`integrity.signature.{algorithm,key_id,value}`).
When the caller holds a verification key, a pack must carry a signature and it must verify;
with no key configured only the checksum is enforced. Key material is never logged and never
part of any error message.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Optional


class PackIntegrityError(Exception):
    """The pack's content does not match its integrity block; it is refused. `reason` carries
    the user-facing refusal text (routers answer with the attribute, not the exception)."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def canonical_bytes(manifest: dict[str, Any]) -> bytes:
    """The manifest without `integrity`, as canonical JSON bytes (sorted keys, compact)."""
    content = {k: v for k, v in manifest.items() if k != "integrity"}
    return json.dumps(content, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def compute_checksum(manifest: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(manifest)).hexdigest()


def sign(manifest: dict[str, Any], key: str, *, key_id: Optional[str] = None) -> dict[str, Any]:
    """The signature block for this manifest's checksum, under `key` (HMAC-SHA256)."""
    checksum = compute_checksum(manifest)
    value = hmac.new(key.encode("utf-8"), checksum.encode("utf-8"), hashlib.sha256).hexdigest()
    signature: dict[str, Any] = {"algorithm": "hmac-sha256", "value": value}
    if key_id:
        signature["key_id"] = key_id
    return signature


def seal(manifest: dict[str, Any], *, key: Optional[str] = None,
         key_id: Optional[str] = None) -> dict[str, Any]:
    """The manifest with its `integrity` block filled in (checksum, and a signature when a
    key is given). What a pack publisher runs last."""
    sealed = {k: v for k, v in manifest.items() if k != "integrity"}
    integrity: dict[str, Any] = {"checksum": compute_checksum(sealed)}
    if key is not None:
        integrity["signature"] = sign(sealed, key, key_id=key_id)
    sealed["integrity"] = integrity
    return sealed


def verify(manifest: dict[str, Any], *, verify_key: Optional[str] = None) -> None:
    """Refuse a manifest whose content does not match its integrity block.

    Raises PackIntegrityError when: the integrity block or checksum is missing; the checksum
    does not match the content (tampered or corrupted); a verification key is configured and
    the pack carries no signature, an unknown algorithm, or a signature that does not verify.
    """
    integrity = manifest.get("integrity")
    if not isinstance(integrity, dict) or not integrity.get("checksum"):
        raise PackIntegrityError(
            "pack refused: no integrity.checksum — a Solution Pack is sealed before install "
            "(integrity.checksum = sha256 over its canonical content)")
    expected = compute_checksum(manifest)
    actual = str(integrity["checksum"])
    if not hmac.compare_digest(expected, actual):
        raise PackIntegrityError(
            f"pack refused: checksum mismatch — the pack's content does not match its "
            f"integrity.checksum (expected {expected}, manifest says {actual}); the pack was "
            f"modified after it was sealed, or corrupted in transit")
    if verify_key is None:
        return
    signature = integrity.get("signature")
    if not isinstance(signature, dict) or not signature.get("value"):
        raise PackIntegrityError(
            "pack refused: this install verifies pack signatures and the pack carries none "
            "(integrity.signature)")
    if signature.get("algorithm") != "hmac-sha256":
        raise PackIntegrityError(
            f"pack refused: unknown signature algorithm "
            f"{signature.get('algorithm')!r} (this install verifies hmac-sha256)")
    expected_sig = hmac.new(verify_key.encode("utf-8"), actual.encode("utf-8"),
                            hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, str(signature["value"])):
        raise PackIntegrityError(
            "pack refused: signature does not verify — the pack was not signed with this "
            "install's pack signing key")
