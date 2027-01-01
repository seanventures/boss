"""A synthetic rulebook for tests and demos: a FICTIONAL regulator, two versions.

Everything here is invented. The regulator ("Examplia Financial Authority"), the rulebook and every
obligation are made up and are not based on any real regulator's text. Files carry a
"SYNTHETIC" marker so they can never be mistaken for a real rulebook.

v2 differs from v1 in exactly three ways (``EXPECTED_DIFF``):
added 3.4 (customer identity verification), changed 2.1 (incident report deadline 72 -> 24 hours),
removed 3.2 (sharing anonymised transaction data).

    from boss_engine.services.regulatory import synthetic
    payload = synthetic.rulebook_bytes("1.0", "pdf")     # or "html" or "text"
    ingest_rulebook(conn, project_id=p, payload=payload, filename="v1.pdf", synthetic=True)
"""
from __future__ import annotations

from typing import Any

REGULATOR = "Examplia Financial Authority (synthetic)"
TITLE = "Operational Resilience Rulebook (synthetic)"
RULEBOOK_ID = "operational-resilience-rulebook-synthetic"
VERSIONS = ("1.0", "2.0")
EFFECTIVE = {"1.0": "2026-01-01", "2.0": "2027-07-01"}

_SECTIONS_V1: list[tuple[str, str, list[str], list[tuple[str, str]]]] = [
    ("1", "Governance", [], [
        ("1.1", "A licensed firm must appoint a senior officer who is accountable for operational resilience."),
        ("1.2", "A licensed firm must review its resilience policy at least once every 12 months."),
    ]),
    ("2", "Incident reporting", ["payment institutions"], [
        ("2.1", "A payment institution must report a material incident to the Authority within 72 hours of detection."),
        ("2.2", "A payment institution must not delay an incident report because its investigation is incomplete."),
    ]),
    ("3", "Customer data", [], [
        ("3.1", "A licensed firm must encrypt personal data at rest and in transit."),
        ("3.2", "A licensed firm may share anonymised transaction data with approved research bodies."),
        ("3.3", "A licensed firm should retain audit log records for at least five years."),
    ]),
]


def _sections(version: str) -> list[tuple[str, str, list[str], list[tuple[str, str]]]]:
    if version not in VERSIONS:
        raise ValueError(f"synthetic versions are {VERSIONS}, not {version!r}")
    out = []
    for num, title, scope, paras in _SECTIONS_V1:
        paras = list(paras)
        if version == "2.0":
            paras = [(k, t.replace("within 72 hours", "within 24 hours")) for k, t in paras
                     if k != "3.2"]
            if num == "3":
                paras.append(("3.4", "A licensed firm must verify the identity of each customer before "
                                     "opening an account."))
        out.append((num, title, scope, paras))
    return out


#: What a correct diff of v1 -> v2 reports (keys).
EXPECTED_DIFF = {"added": ["3.4"], "changed": ["2.1"], "removed": ["3.2"]}


def rulebook_lines(version: str) -> list[str]:
    _sections(version)  # refuses an unknown version
    lines = [TITLE, f"Issued by: {REGULATOR}", f"Version: {version}", f"Effective: {EFFECTIVE[version]}",
             "Status: in force", "Data classification: SYNTHETIC test data, not a real rulebook", ""]
    for num, title, scope, paras in _sections(version):
        lines.append(f"{num}. {title}")
        if scope:
            lines.append("Applies to: " + ", ".join(scope))
        lines += [f"{k} {t}" for k, t in paras]
        lines.append("")
    return lines


def rulebook_text(version: str) -> str:
    return "\n".join(rulebook_lines(version))


def rulebook_html(version: str) -> str:
    from html import escape

    out = ["<!DOCTYPE html>", "<html><head>", f"<title>{escape(TITLE)}</title>",
           f'<meta name="rulebook-version" content="{version}">',
           f'<meta name="rulebook-effective" content="{EFFECTIVE[version]}">',
           f'<meta name="rulebook-regulator" content="{escape(REGULATOR)}">',
           "</head><body>", f"<h1>{escape(TITLE)}</h1>", "<p>SYNTHETIC test data, not a real rulebook.</p>"]
    for num, title, scope, paras in _sections(version):
        out.append(f"<h2>{num}. {escape(title)}</h2>")
        if scope:
            out.append(f"<p>Applies to: {escape(', '.join(scope))}</p>")
        out.append("<ul>" + "".join(f"<li>{k} {escape(t)}</li>" for k, t in paras) + "</ul>")
    out.append("</body></html>")
    return "\n".join(out)


def _pdf_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def pdf_from_lines(lines: list[str], per_page: int = 40) -> bytes:
    """A minimal text PDF (Helvetica, one line per row); enough for a text extractor, no library."""
    chunks = [lines[i:i + per_page] for i in range(0, len(lines), per_page)] or [[]]
    objs: list[bytes] = []
    n_pages = len(chunks)
    # 1 catalog, 2 pages, 3 font, then page+content pairs
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n_pages))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, chunk in enumerate(chunks):
        content = "BT /F1 10 Tf 13 TL 50 780 Td " + " ".join(f"({_pdf_escape(row)}) Tj T*" for row in chunk) + " ET"
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} 0 R "
                    f"/Resources << /Font << /F1 3 0 R >> >> >>".encode())
        data = content.encode("latin-1", "replace")
        objs.append(b"<< /Length " + str(len(data)).encode() + b" >>\nstream\n" + data + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def rulebook_bytes(version: str, fmt: str = "pdf") -> bytes:
    """The synthetic rulebook at ``version`` ("1.0" or "2.0") as ``pdf``, ``html`` or ``text``."""
    if fmt == "pdf":
        return pdf_from_lines(rulebook_lines(version))
    if fmt == "html":
        return rulebook_html(version).encode("utf-8")
    if fmt == "text":
        return rulebook_text(version).encode("utf-8")
    raise ValueError("fmt must be pdf, html or text")


def ingest_synthetic(connection: Any, *, project_id: str, versions: tuple[str, ...] = VERSIONS,
                     fmt: str = "pdf", actor_ref: str = "synthetic-seed") -> list[dict[str, Any]]:
    """Grant the pack and ingest the synthetic rulebook versions in order; returns each result."""
    from . import ensure_pack, ingest_rulebook

    ensure_pack(connection, project_id=project_id, set_by=actor_ref)
    return [ingest_rulebook(connection, project_id=project_id, payload=rulebook_bytes(v, fmt),
                            filename=f"synthetic-rulebook-v{v}.{'pdf' if fmt == 'pdf' else fmt}",
                            rulebook_id=RULEBOOK_ID, actor_ref=actor_ref, synthetic=True)
            for v in versions]
