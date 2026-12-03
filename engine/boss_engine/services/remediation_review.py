"""A REMEDIATION'S REVIEW JUDGES THE FIX, NOT ANOTHER FILE (video 2, practice run 8).

The partner's corrected tenant file reached review with three MAJOR findings, all of them about
correct partner fixes: "`api_key_ref` replaces an inline-secret finding reserved for a person",
"the exact dashboard origin was not named in the input; keep the supplied wildcard", "the
`/v1/admin/accounts` route is missing". The reviewer had looked for "the recorded pre-fix
fixture", found the repository's `examples/lumen-pay.bad.yaml` and judged the delivered file
against THAT file's violations. Nothing told it which file this run started from.

The brief now names the original (input_fidelity.original_lines). And the review's findings are
held to it here, whatever a model read — one rule, before any gate, comment, follow-up or ledger
row reads the review:

  * A finding ON A LINE THE ORIGINAL ALREADY HAD, unchanged by the fix, is about the partner's
    file, not this change: it never blocks and never becomes a follow-up.
  * A finding that names something (a path, a key, a value in backticks) that is in NEITHER the
    original nor the delivered file was judged against a different file: same.

Such a finding is kept in the review's words as a NIT marked "not this fix", so the record
still shows what the reviewer said; a review whose every blocking finding was one of these no
longer refutes the change.
"""
from __future__ import annotations

import re
from typing import Any, Optional

#: The words a demoted finding starts with.
NOT_THIS_FIX = "[not this fix"
_TOKEN = re.compile(r"`([^`\n]{2,120})`|(?<![\w/])(/[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-{}]+)+)")
_VERDICT = re.compile(r"(?im)^(\s*VERDICT:\s*)REFUTED\b")
_BLOCKING = ("blocker", "major")


def _lines(text: Optional[str]) -> list[str]:
    return [ln.strip() for ln in str(text or "").splitlines()]


def _same_file(path: Optional[str], target: str) -> bool:
    if not path or not target:
        return False
    p, t = path.strip().lstrip("./"), target.strip().lstrip("./")
    return p == t or t.endswith("/" + p) or p.endswith("/" + t)


def _names(text: str) -> list[str]:
    out = []
    for m in _TOKEN.finditer(text or ""):
        tok = (m.group(1) or m.group(2) or "").strip()
        if tok and not tok.startswith(("http://", "https://")):
            out.append(tok)
    return out


def unchanged_lines(original: Optional[str], delivered: Optional[str]) -> set[int]:
    """0-based indexes of the delivered file's lines the fix left as the original had them (the
    diff's equal runs: a line the fix added is never one, even when its words repeat one)."""
    import difflib

    a, b = _lines(original), _lines(delivered)
    out: set[int] = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            out.update(range(j1, j2))
    return out


def why_not_this_fix(finding: Any, *, target: str, original: Optional[str],
                     delivered: Optional[str]) -> Optional[str]:
    """Why a review finding is not about this fix, or None when it is (module rules)."""
    if original is None or delivered is None:
        return None
    path = getattr(finding, "path", None)
    line = getattr(finding, "line", None)
    body = str(getattr(finding, "body", "") or "")
    out_lines = _lines(delivered)
    if _same_file(path, target) and line and 1 <= int(line) <= len(out_lines):
        if out_lines[int(line) - 1] and (int(line) - 1) in unchanged_lines(original, delivered):
            return "the partner's own line, unchanged by the fix"
    if path and not _same_file(path, target):
        return None
    names = _names(body)
    both = f"{original}\n{delivered}"
    missing = [n for n in names if n not in both and n.strip("/") not in both]
    if missing and len(missing) == len(names):
        return f"names {', '.join(f'`{n}`' for n in missing[:3])}, which this run's file never had"
    return None


def scope_summary(summary: str, *, target: str, original: Optional[str],
                  delivered: Optional[str]) -> tuple[str, list[dict]]:
    """(the review summary with every finding that is not about this fix made a NIT marked
    "not this fix", what was demoted). A summary whose every BLOCKER/MAJOR was demoted no longer
    says REFUTED. Unchanged when the run remediates no file."""
    from .review_comments import _FINDING_RE, parse_findings

    if not summary or original is None or delivered is None:
        return summary, []
    found = parse_findings(summary)
    matches = list(_FINDING_RE.finditer(summary))
    if len(found) != len(matches):
        return summary, []
    demoted: list[dict] = []
    out = summary
    for m, f in reversed(list(zip(matches, found))):
        why = why_not_this_fix(f, target=target, original=original, delivered=delivered)
        if not why:
            continue
        demoted.append({"severity": f.severity, "path": f.path, "line": f.line,
                        "text": f.body, "why": why})
        where = f" {f.path}:{f.line}" if f.path and f.line else ""
        new = f"FINDING: NIT{where} — {NOT_THIS_FIX}: {why}] {f.body}"
        out = out[:m.start()] + m.group(0)[: len(m.group(0)) - len(m.group(0).lstrip())] + new \
            + out[m.end():]
    if not demoted:
        return summary, []
    left = [f for f in parse_findings(out) if f.severity in _BLOCKING]
    if not left and any(d["severity"] in _BLOCKING for d in demoted):
        out = _VERDICT.sub(r"\1SURVIVED", out)
    demoted.reverse()
    return out, demoted
