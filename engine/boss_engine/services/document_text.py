"""The words in a document a person handed BOSS: one PDF reader, shared.

Drive briefs (``drive_media.read_document``) and Knowledge Graph › Documents uploads
(``knowledge/document_upload.py``) read a PDF through ``pdf_pages`` here, so the two can never
disagree about what a page says. A page's text is what pypdf lifts out, with the spacing
artefacts of painted glyphs removed and Tamil-style vowel signs put back in the order a reader
wrote them (``drive_media._tidied`` / ``in_the_order_a_reader_wrote_it``).

Pages are kept apart (an upload cites "p. 12"), and a PDF with no text on any page — a scan, or
pages exported as images — is refused in words, never returned as an empty document.
"""
from __future__ import annotations

import io


# Hard limits on what the one PDF reader will parse, whoever calls it. pypdf runs in the API and
# worker processes, so a hostile or broken PDF must not be able to hold a worker on a parse
# (pypdf's DoS advisories are all about crafted structure). The callers have their own, smaller
# byte caps (a Knowledge Graph upload 20 MB, a Drive brief 5 MB); these are the backstop for any
# caller that has none.
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 1000


class DocumentTextError(ValueError):
    """The document cannot be read, said in words a person can act on."""


def pdf_pages(payload: bytes, name: str, *, advice: str = "") -> list[str]:
    """The text of every page of a PDF, in page order (an empty string for a page with none).

    Raises DocumentTextError when pypdf is missing, the file is over MAX_PDF_BYTES or
    MAX_PDF_PAGES, it is not a readable PDF, or no page holds any text. ``advice`` is appended
    to a refusal: what the caller's person can do instead.
    """
    from .drive_media import _tidied, in_the_order_a_reader_wrote_it

    tail = f" {advice.strip()}" if advice.strip() else ""
    try:
        from pypdf import PdfReader
    except ModuleNotFoundError as exc:  # pragma: no cover - a deployment fault, not a user one
        raise DocumentTextError(
            f"'{name}' is a PDF and this install cannot read PDFs: pypdf is not present.{tail}"
        ) from exc
    if len(payload) > MAX_PDF_BYTES:
        raise DocumentTextError(
            f"'{name}' is {len(payload) / (1024 * 1024):.1f} MB; this reads PDFs up to "
            f"{MAX_PDF_BYTES // (1024 * 1024)} MB. Split it into smaller files.{tail}")
    try:
        reader = PdfReader(io.BytesIO(payload))
        count = len(reader.pages)
    except Exception as exc:  # pypdf raises a family of its own errors for a damaged file
        raise DocumentTextError(
            f"Could not read '{name}' as a PDF: {exc}. If it is encrypted or damaged, open it "
            f"and save it again.{tail}") from exc
    if count > MAX_PDF_PAGES:
        raise DocumentTextError(
            f"'{name}' has {count} pages; this reads PDFs of up to {MAX_PDF_PAGES} pages. "
            f"Split it into smaller files.{tail}")
    try:
        raw = [(page.extract_text() or "") for page in reader.pages]
    except Exception as exc:  # pypdf raises a family of its own errors for a damaged file
        raise DocumentTextError(
            f"Could not read '{name}' as a PDF: {exc}. If it is encrypted or damaged, open it "
            f"and save it again.{tail}") from exc
    pages = [in_the_order_a_reader_wrote_it(_tidied(page)) if page.strip() else "" for page in raw]
    if not any(page.strip() for page in pages):
        raise DocumentTextError(
            f"'{name}' is a PDF with {len(raw)} page(s) and no text in any of them — the pages "
            f"are images, so the words are part of the picture and there is nothing to lift "
            f"out.{tail}")
    return pages


def pdf_text(payload: bytes, name: str, *, advice: str = "") -> str:
    """Every page's text joined in order, blank pages left out."""
    return "\n\n".join(page for page in pdf_pages(payload, name, advice=advice) if page.strip())
