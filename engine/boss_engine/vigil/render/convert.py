"""The weekly review's HTML fragments (render/weekly.py) for the other two exports.

- ``to_markdown``: plain Markdown (headings, paragraphs, links, lists, tables, bold); nothing of
  the HTML survives, so the Markdown export reads as Markdown everywhere it is pasted.
- ``to_storage``: Confluence storage format. Elements storage does not have are mapped to what
  it does: ``<details>`` to an expand macro, ``<span id>`` to an anchor macro, ``<meter>`` to its
  number, ``<article>``/``<section>``/``<div>`` dropped (their content kept), ``<nav>`` dropped
  whole, ``<small>`` to emphasis; ``class``/``aria-*``/``id`` attributes removed.
"""
from __future__ import annotations

import re
from html import escape, unescape
from html.parser import HTMLParser


#: Every character Markdown (CommonMark, GFM tables) gives meaning in running text. Ticket and
#: metric text is data: an escaped "<script>", "[x](javascript:...)" or "![](...)" stays text.
_MD_SPECIAL = re.compile(r"([\\`*_\[\]()<>!|])")


def md_text(text: str) -> str:
    """Text with every Markdown control character escaped (no live link, image, tag or cell)."""
    return _MD_SPECIAL.sub(r"\\\1", text)


def md_url(href: str) -> str:
    """A link target for Markdown: only an http(s) URL (evidence.safe_url), written in angle
    brackets with the characters that could end or break it percent-encoded; else ""."""
    from .evidence import safe_url

    href = (href or "").strip()
    if not href or not safe_url(href):
        return ""
    for ch, enc in (("%", "%25"), (" ", "%20"), ("<", "%3C"), (">", "%3E"), ("(", "%28"),
                    (")", "%29"), ("\n", ""), ("\r", "")):
        if ch == "%":
            href = re.sub(r"%(?![0-9A-Fa-f]{2})", enc, href)
        else:
            href = href.replace(ch, enc)
    return f"<{href}>"


class _Md(HTMLParser):
    BLOCK = {"p", "div", "article", "section", "details", "h1", "h2", "h3", "h4", "h5", "h6",
             "ul", "ol", "table", "figure"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.href: list[str] = []
        self.text: list[list[str]] = [[]]
        self.skip = 0
        self.table: list[list[str]] | None = None
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.list_depth = 0

    def _emit(self, s: str) -> None:
        if self.cell is not None:
            self.cell.append(s)
        else:
            self.out.append(s)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("nav", "style", "script", "svg"):
            self.skip += 1
            return
        if self.skip:
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in ("p", "div", "article", "section", "details", "figure"):
            self._emit("\n\n")
        elif tag == "summary":
            self._emit("\n\n**")
        elif tag in ("b", "strong"):
            self._emit("**")
        elif tag in ("em", "i", "small"):
            self._emit(" _" if tag == "small" else "_")
        elif tag == "br":
            self._emit("  \n" if self.cell is None else " ")
        elif tag == "a":
            self.href.append(a.get("href") or "")
            self._emit("[")
        elif tag in ("ul", "ol"):
            self.list_depth += 1
            self._emit("\n")
        elif tag == "li":
            self._emit("\n" + "  " * (self.list_depth - 1) + "- ")
        elif tag == "table":
            self.table = []
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.cell = []
        elif tag == "meter":
            self._emit(str(a.get("value") or ""))

    def handle_endtag(self, tag):
        if tag in ("nav", "style", "script", "svg"):
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "summary":
            self._emit("**\n")
        elif tag in ("b", "strong"):
            self._emit("**")
        elif tag in ("em", "i", "small"):
            self._emit("_")
        elif tag == "a":
            href = self.href.pop() if self.href else ""
            self._emit(f"]({md_url(href)})" if md_url(href) else "]")
        elif tag in ("ul", "ol"):
            self.list_depth = max(0, self.list_depth - 1)
            self._emit("\n")
        elif tag in ("td", "th") and self.row is not None and self.cell is not None:
            self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip().replace("|", "\\|"))
            self.cell = None
        elif tag == "tr" and self.table is not None and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            rows, self.table = self.table, None
            if rows:
                width = max(len(r) for r in rows)
                rows = [r + [""] * (width - len(r)) for r in rows]
                lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
                lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                self._emit("\n\n" + "\n".join(lines) + "\n\n")
        elif tag in ("p", "div", "article", "section", "details", "figure", "h1", "h2", "h3",
                     "h4", "h5", "h6"):
            self._emit("\n\n")

    def handle_data(self, data):
        if self.skip:
            return
        text = data if self.cell is not None else re.sub(r"\s+", " ", data)
        self._emit(md_text(text) if text.strip() else text)


def to_markdown(html: str) -> str:
    p = _Md()
    p.feed(html or "")
    p.close()
    text = "".join(p.out)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_EXPAND_OPEN = re.compile(r"<details[^>]*>\s*<summary[^>]*>(.*?)</summary>", re.S)


def to_storage(html: str) -> str:
    s = html or ""
    s = re.sub(r"<nav\b.*?</nav>", "", s, flags=re.S)
    s = re.sub(r"<meter\b[^>]*\bvalue=\"([^\"]*)\"[^>]*>\s*</meter>", r"\1", s)
    s = re.sub(r"<meter\b[^>]*/?>(\s*</meter>)?", "", s)
    s = re.sub(r'<span\s+id="([^"]+)"\s*>\s*</span>',
               lambda m: ('<ac:structured-macro ac:name="anchor"><ac:parameter ac:name="">'
                          + escape(unescape(m[1])) + "</ac:parameter></ac:structured-macro>"), s)
    s = _EXPAND_OPEN.sub(
        lambda m: ('<ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">'
                   + escape(unescape(re.sub(r"<[^>]+>", "", m[1])).strip())
                   + "</ac:parameter><ac:rich-text-body>"), s)
    s = s.replace("</details>", "</ac:rich-text-body></ac:structured-macro>")
    s = re.sub(r"</?(?:article|section|div|figure)\b[^>]*>", "", s)
    s = re.sub(r"<small\b[^>]*>", "<em>", s).replace("</small>", "</em>")
    s = re.sub(r'\s(?:class|id|aria-[a-z-]+|style|data-[a-z-]+|role)="[^"]*"', "", s)
    return s
