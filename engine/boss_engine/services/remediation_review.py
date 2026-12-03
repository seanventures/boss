"""A REMEDIATION'S REVIEW JUDGES THE FIX, NOT ANOTHER FILE (video 2, practice run 8).

The partner's corrected tenant file reached review with three MAJOR findings, all of them about
correct partner fixes: "`api_key_ref` replaces an inline-secret finding reserved for a person",
"the exact dashboard origin was not named in the input; keep the supplied wildcard", "the
`/v1/admin/accounts` route is missing". The reviewer had looked for "the recorded pre-fix
fixture", found the repository's `examples/lumen-pay.bad.yaml` and judged the delivered file
against THAT file's violations. Nothing told it which file this run started from.

The brief now names the original (input_fidelity.original_lines). And the review's findings are
held to it here, whatever a model read — before any gate, comment, follow-up or ledger row reads
the review:

  * ONLY A FINDING JUDGED AGAINST ANOTHER FILE IS SET ASIDE: one whose path is a file outside
    the change (neither the partner's input nor the delivered file), or one that names
    something (a path, a key, a value in backticks) in NEITHER the original nor the delivered
    file. It is kept in
    the reviewer's words as a NIT marked "not this fix"; a review whose every blocking finding
    was one of these no longer refutes the change.
  * A FINDING ON THE PARTNER'S OWN LINE (unchanged by the fix) is NEVER set aside (PR #446
    review: an inline `api_key`, `auth: none` on an admin route and wildcard CORS with
    credentials, all on the partner's lines, would have reached production). It keeps its
    severity — a BLOCKER, MAJOR or security finding still blocks — and says so: "in the
    partner's file, not introduced by the fix", for a person to decide.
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


#: Words that make a finding a security finding, whatever severity the reviewer gave it.
_SECURITY = re.compile(r"(?i)secret|api[_ ]?key|token|password|credential|auth|cors|origin|"
                       r"wildcard|tls|https?\b|plaintext|admin|internal|debug|expos|inject|"
                       r"scope|jwks|issuer|audience")
#: What a finding on the partner's own line says first.
PARTNERS_LINE = "[in the partner's file, not introduced by the fix — a person decides]"


def on_partners_line(finding: Any, *, target: str, original: Optional[str],
                     delivered: Optional[str]) -> bool:
    """The finding is anchored on a line of the delivered file the fix left as the original
    had it."""
    if original is None or delivered is None:
        return False
    path = getattr(finding, "path", None)
    line = getattr(finding, "line", None)
    out_lines = _lines(delivered)
    return bool(_same_file(path, target) and line and 1 <= int(line) <= len(out_lines)
                and out_lines[int(line) - 1]
                and (int(line) - 1) in unchanged_lines(original, delivered))


def why_not_this_fix(finding: Any, *, target: str, original: Optional[str],
                     delivered: Optional[str], inputs: tuple = ()) -> Optional[str]:
    """Why a review finding was judged against ANOTHER file (it names only things neither the
    original nor the delivered file has), or None. A finding on the partner's own line is never
    one: it is about the file that ships (`on_partners_line`)."""
    if original is None or delivered is None:
        return None
    path = getattr(finding, "path", None)
    if path and not any(_same_file(path, f) for f in (target, *inputs) if f):
        # A FILE OUTSIDE THE CHANGE (`examples/lumen-pay.bad.yaml`): neither the partner's
        # input nor the delivered file, so not this change's defect.
        return f"about `{path}`, a file outside this change"
    if on_partners_line(finding, target=target, original=original, delivered=delivered):
        return None
    names = _names(str(getattr(finding, "body", "") or ""))
    both = f"{original}\n{delivered}"
    missing = [n for n in names if n not in both and n.strip("/") not in both]
    if missing and len(missing) == len(names):
        return f"names {', '.join(f'`{n}`' for n in missing[:3])}, which this run's file never had"
    return None


def is_security(finding: Any) -> bool:
    return bool(_SECURITY.search(str(getattr(finding, "body", "") or "")))


def scope_summary(summary: str, *, target: str, original: Optional[str],
                  delivered: Optional[str], inputs: tuple = ()) -> tuple[str, list[dict]]:
    """(the review summary held to this run's file, what changed): a finding judged against
    another file becomes a NIT marked "not this fix" (`demoted`); a finding on the partner's own
    line keeps its severity and says PARTNERS_LINE (`partner_line`, `blocks` when it is a
    BLOCKER/MAJOR or a security finding). A summary whose every BLOCKER/MAJOR was demoted no
    longer says REFUTED. Unchanged when the run remediates no file."""
    from .review_comments import _FINDING_RE, parse_findings

    if not summary or original is None or delivered is None:
        return summary, []
    found = parse_findings(summary)
    matches = list(_FINDING_RE.finditer(summary))
    if len(found) != len(matches):
        return summary, []
    changed: list[dict] = []
    out = summary
    for m, f in reversed(list(zip(matches, found))):
        where = f" {f.path}:{f.line}" if f.path and f.line else ""
        why = why_not_this_fix(f, target=target, original=original, delivered=delivered,
                               inputs=inputs)
        if why:
            changed.append({"severity": f.severity, "path": f.path, "line": f.line,
                            "text": f.body, "why": why, "demoted": True})
            new = f"FINDING: NIT{where} — {NOT_THIS_FIX}: {why}] {f.body}"
        elif on_partners_line(f, target=target, original=original, delivered=delivered):
            if f.body.startswith(PARTNERS_LINE):
                continue
            blocks = f.severity in _BLOCKING or is_security(f)
            # A security finding the reviewer graded low still blocks: the file ships.
            sev = f.severity if f.severity in _BLOCKING or not blocks else "major"
            changed.append({"severity": sev, "path": f.path, "line": f.line, "text": f.body,
                            "why": "partner_line", "partner_line": True, "blocks": blocks})
            new = f"FINDING: {sev.upper()}{where} — {PARTNERS_LINE} {f.body}"
        else:
            continue
        out = out[:m.start()] + m.group(0)[: len(m.group(0)) - len(m.group(0).lstrip())] + new \
            + out[m.end():]
    if not changed:
        return summary, []
    left = [f for f in parse_findings(out) if f.severity in _BLOCKING]
    if not left and any(d.get("demoted") and d["severity"] in _BLOCKING for d in changed):
        out = _VERDICT.sub(r"\1SURVIVED", out)
    changed.reverse()
    return out, changed
