"""Claim document checks: what an FNOL or an adjuster may upload.

A document is accepted only when ALL of these hold, and a refusal names the one that failed:
  * its document type (photo, police_report, ...) is one the pack knows;
  * its size is above zero and at most `rules.max_document_mb`;
  * its CONTENT is one of `rules.allowed_document_types` — judged from the file's own leading
    bytes, never from the name or the browser's Content-Type. A declared type that disagrees
    with the content (an .exe renamed .pdf) is refused;
  * the claim holds fewer than `rules.max_documents_per_claim` documents.
The file name is kept for display only, reduced to a safe basename."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Optional

DOCUMENT_KINDS = ("photo", "police_report", "repair_estimate", "invoice", "medical_report",
                  "proof_of_ownership", "other")

#: media type -> (leading-byte signatures, the extensions that may carry it)
SIGNATURES: dict[str, tuple[tuple[bytes, ...], tuple[str, ...]]] = {
    "application/pdf": ((b"%PDF-",), (".pdf",)),
    "image/jpeg": ((b"\xff\xd8\xff",), (".jpg", ".jpeg")),
    "image/png": ((b"\x89PNG\r\n\x1a\n",), (".png",)),
    "image/webp": ((b"RIFF",), (".webp",)),
}


class DocumentRefused(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def sniff(content: bytes) -> Optional[str]:
    """The media type the bytes themselves say, or None."""
    for media_type, (magic, _) in SIGNATURES.items():
        if any(content.startswith(m) for m in magic):
            if media_type == "image/webp" and content[8:12] != b"WEBP":
                continue
            return media_type
    return None


def safe_name(name: str) -> str:
    base = re.split(r"[\\/]", str(name or ""))[-1]
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .")
    return (base or "document")[:120]


@dataclass(frozen=True)
class CheckedDocument:
    kind: str
    filename: str
    media_type: str
    size: int
    sha256: str


def check_document(*, kind: str, filename: str, content: bytes,
                   declared_type: Optional[str], allowed_types: list[str],
                   max_bytes: int, existing_count: int,
                   max_per_claim: int) -> CheckedDocument:
    if kind not in DOCUMENT_KINDS:
        raise DocumentRefused("unknown_kind",
                              f"document type must be one of {', '.join(DOCUMENT_KINDS)}")
    size = len(content)
    if size == 0:
        raise DocumentRefused("empty", "the file is empty")
    if size > max_bytes:
        raise DocumentRefused(
            "too_large", f"the file is {size / 1048576:.1f} MB; the limit is "
                         f"{max_bytes / 1048576:.0f} MB")
    if existing_count >= max_per_claim:
        raise DocumentRefused("too_many", f"a claim holds at most {max_per_claim} documents")
    actual = sniff(content)
    if actual is None or actual not in allowed_types:
        allowed = ", ".join(t.split("/")[-1].upper() for t in allowed_types)
        raise DocumentRefused("type_not_allowed",
                              f"this file is not an accepted type (accepted: {allowed})")
    declared = (declared_type or "").split(";")[0].strip().lower()
    if declared and declared not in ("application/octet-stream", actual):
        raise DocumentRefused("type_mismatch",
                              f"the file says it is {declared} but its content is {actual}")
    name = safe_name(filename)
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    if ext and ext not in SIGNATURES[actual][1]:
        raise DocumentRefused("type_mismatch",
                              f"the file is named {ext} but its content is {actual}")
    return CheckedDocument(kind=kind, filename=name, media_type=actual, size=size,
                           sha256=hashlib.sha256(content).hexdigest())
