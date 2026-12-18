"""The one PDF reader (services/document_text.pdf_pages) refuses oversize input before pypdf
works on it (security audit D-02: pypdf's DoS advisories are reachable through uploaded PDFs).

Every caller (Knowledge Graph uploads, Drive briefs) reads PDFs through this function, so the limit
holds for a caller that forgets its own byte cap. Also pins pypdf at the release that fixes the
audited advisories.
"""
from __future__ import annotations

import io

import pypdf
import pytest
from pypdf import PdfWriter

from boss_engine.services import document_text
from boss_engine.services.document_text import DocumentTextError, pdf_pages


def _blank_pdf(pages: int) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_pypdf_is_at_the_release_that_fixes_the_audited_dos_advisories():
    version = tuple(int(p) for p in pypdf.__version__.split(".")[:3])
    assert version >= (6, 21, 4), f"pypdf {pypdf.__version__} is below 6.21.4 (audit D-02)"


def test_a_pdf_over_the_byte_limit_is_refused_before_it_is_parsed(monkeypatch):
    def must_not_parse(*_a, **_k):
        raise AssertionError("pypdf was asked to parse an oversize file")

    monkeypatch.setattr(pypdf, "PdfReader", must_not_parse)
    payload = b"%PDF-1.7\n" + b"0" * document_text.MAX_PDF_BYTES
    with pytest.raises(DocumentTextError, match="MB") as exc:
        pdf_pages(payload, "huge.pdf", advice="Link a smaller file.")
    assert "huge.pdf" in str(exc.value) and "Link a smaller file." in str(exc.value)


def test_a_pdf_over_the_page_limit_is_refused_before_any_page_is_read(monkeypatch):
    monkeypatch.setattr(document_text, "MAX_PDF_PAGES", 3)
    with pytest.raises(DocumentTextError, match="4 pages"):
        pdf_pages(_blank_pdf(4), "long.pdf")


def test_a_pdf_within_the_limits_is_read_as_before():
    # Blank pages have no text: the existing "no text in any page" refusal, not a limit refusal.
    with pytest.raises(DocumentTextError, match="no text"):
        pdf_pages(_blank_pdf(2), "scan.pdf")


def test_garbage_is_refused_in_words_not_with_a_pypdf_traceback():
    with pytest.raises(DocumentTextError, match="Could not read 'x.pdf' as a PDF"):
        pdf_pages(b"%PDF-1.7\nthis is not a pdf", "x.pdf")
