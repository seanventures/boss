"""A small, deterministic PDF writer for the evidence pack and the SAR export (reportlab only).

Deterministic on purpose: `invariant=1` fixes the creation date and the document id, so the same
content always gives the same bytes and the same SHA-256 (a rebuilt pack can be compared byte for
byte). Every string is escaped: case data is data, never markup.
"""
from __future__ import annotations

import html
import io
import math
from typing import Any, Iterable, Mapping, Optional, Sequence

from reportlab.graphics.shapes import Circle, Drawing, Line, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

_SS = getSampleStyleSheet()
H1 = ParagraphStyle("h1", parent=_SS["Heading1"], fontSize=16, spaceAfter=6)
H2 = ParagraphStyle("h2", parent=_SS["Heading2"], fontSize=12, spaceBefore=8, spaceAfter=4)
BODY = ParagraphStyle("body", parent=_SS["BodyText"], fontSize=9, leading=12)
SMALL = ParagraphStyle("small", parent=BODY, fontSize=7.5, leading=9)


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=False)


class Doc:
    """Append headings, paragraphs and tables, then `render()`."""

    def __init__(self, title: str, *, footer: str = ""):
        self.title = title
        self.footer = footer
        self.flow: list[Any] = []

    def h1(self, text: str) -> None:
        self.flow.append(Paragraph(esc(text), H1))

    def h2(self, text: str) -> None:
        self.flow.append(Paragraph(esc(text), H2))

    def p(self, text: str, *, small: bool = False) -> None:
        for line in str(text).split("\n"):
            self.flow.append(Paragraph(esc(line) or "&nbsp;", SMALL if small else BODY))

    def kv(self, rows: Iterable[tuple[str, Any]]) -> None:
        self.table([(k, v) for k, v in rows], header=None, widths=(45 * mm, 125 * mm))

    def table(self, rows: Sequence[Sequence[Any]], *, header: Optional[Sequence[str]],
              widths: Optional[Sequence[float]] = None) -> None:
        data = ([[Paragraph(f"<b>{esc(h)}</b>", SMALL) for h in header]] if header else []) + [
            [Paragraph(esc(c), SMALL) for c in row] for row in rows]
        if not data:
            self.p("(none)")
            return
        t = Table(data, colWidths=widths, repeatRows=1 if header else 0)
        t.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke if header else colors.white),
        ]))
        self.flow.append(t)

    def graph(self, nodes: Sequence[str], edges: Sequence[Mapping[str, Any]]) -> None:
        """A static linked-entities picture: nodes on a circle, edges as lines (SPEC §7.2.6)."""
        if not nodes:
            self.p("(no linked entities)")
            return
        w, h, r = 170 * mm, 80 * mm, 30 * mm
        d = Drawing(w, h)
        pos = {}
        for i, node in enumerate(nodes):
            angle = 2 * math.pi * i / len(nodes)
            pos[node] = (w / 2 + r * 1.8 * math.cos(angle), h / 2 + r * math.sin(angle))
        for e in edges:
            a, b = pos.get(str(e.get("source"))), pos.get(str(e.get("target")))
            if a and b:
                d.add(Line(a[0], a[1], b[0], b[1], strokeColor=colors.grey, strokeWidth=0.6))
        for node, (x, y) in pos.items():
            d.add(Circle(x, y, 3, fillColor=colors.HexColor("#2457C5"), strokeColor=None))
            d.add(String(x + 4, y + 3, node[:24], fontSize=6))
        self.flow.append(d)

    def space(self, height: float = 4) -> None:
        self.flow.append(Spacer(1, height * mm))

    def page_break(self) -> None:
        self.flow.append(PageBreak())

    def render(self) -> bytes:
        out = io.BytesIO()
        footer = self.footer

        def _footer(canvas, doc):  # noqa: ANN001 — reportlab's callback shape
            canvas.saveState()
            canvas.setFont("Helvetica", 7)
            canvas.drawString(15 * mm, 10 * mm, footer[:140])
            canvas.drawRightString(195 * mm, 10 * mm, f"page {doc.page}")
            canvas.restoreState()

        doc = SimpleDocTemplate(out, pagesize=A4, title=self.title, author="case-mgmt-aml",
                                invariant=1, leftMargin=15 * mm, rightMargin=15 * mm,
                                topMargin=15 * mm, bottomMargin=18 * mm)
        doc.build(list(self.flow), onFirstPage=_footer, onLaterPages=_footer)
        return out.getvalue()
