"""Redaction for what Vigil keeps or shows of text it did not write: log lines, ticket titles,
root-cause learnings.

``services.redaction`` masks credentials and personal data (emails, phones, card numbers, IPv4).
On top of it:

- IPv6 addresses;
- session and request ids (``session=``, ``sid=``, ``token=``, ``req_id=`` values) and long hex
  or base64 ids;
- people and organisations: the names a run saw on tickets (requesters, customers) and the
  health skill's own names (owners, teams, on-call rotations), replaced by a neutral word.

Names are never persisted, in clear or hashed: a step that needs them (impact, root cause,
feedback) re-reads the run's tickets and health skills into memory (``run_name_hashes``) and
hashes their words with a salt that lives only in this process.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from typing import Any, Iterable, Mapping, Sequence

_IPV6_CAND = re.compile(r"(?<![0-9A-Za-z:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}"
                        r"(?:%\w+)?(?![0-9A-Za-z:])")


def _ipv6(m: "re.Match[str]") -> str:
    t = m.group(0)
    groups = t.split("%")[0].split(":")
    # A time (10:20:30) is not an address: an address has "::" or a hex letter, and 3+ groups.
    if "::" in t or any(ch in "abcdefABCDEF" for ch in t) or len(groups) >= 6:
        return "[IPV6]"
    return t


_SESSION = re.compile(r"(?i)\b(session(?:_?id)?|sid|sess|token|auth|req(?:uest)?_?id|trace_?id|"
                      r"span_?id|correlation_?id|cookie|jsessionid|phpsessid)\s*[=:]\s*"
                      r"['\"]?[^\s'\",;&]+")
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_LONG_B64 = re.compile(r"(?<![A-Za-z0-9+/_-])(?=[A-Za-z0-9+/_-]*\d)(?=[A-Za-z0-9+/_-]*[A-Za-z])"
                       r"[A-Za-z0-9+/_-]{24,}={0,2}(?![A-Za-z0-9+/_-])")
_WORD = re.compile(r"[A-Za-z][A-Za-z'.&-]+")
#: Metric identifiers: snake_case with a unit/total suffix or several underscores, and
#: PromQL selectors.
_METRIC = re.compile(r"\b[A-Za-z_:][\w:]*\{[^}]*\}|\b[a-z][a-z0-9]*(?:_[a-z0-9]+){2,}\b|"
                     r"\b[a-z][a-z0-9]*_(?:total|seconds|bytes|count|sum|bucket|ratio|rate|"
                     r"percent|ms)\b")
#: Per-process and never written anywhere: a hash computed here cannot be reversed by anyone
#: reading a run folder, because no hash is kept there.
_SALT = secrets.token_hex(16) + ":"


def name_hash(word: str) -> str:
    return hashlib.sha256((_SALT + word.strip().lower()).encode()).hexdigest()[:16]


def name_hashes(names: Iterable[str]) -> list[str]:
    """Salted hashes of every word of every name (a name may appear in part: "Northwind")."""
    out: set[str] = set()
    for n in names or ():
        for w in _WORD.findall(str(n or "")):
            if len(w) >= 3 and w.lower() not in _COMMON:
                out.add(name_hash(w))
    return sorted(out)


#: Words never treated as names even when a requester field holds them.
_COMMON = frozenset("""the and inc ltd llc corp company team support customer user admin
service api ops on-call oncall primary secondary""".split())


def skill_names(skills: Sequence[Mapping]) -> list[str]:
    """PEOPLE a health skill names: owners given as a person (``name`` / ``person``). Teams,
    on-call rotations and channels are not people and are never redacted (#549 re-test P-5:
    a team called "edge" turned "example-org/edge" into "example-org/[NAME]")."""
    out = []
    for sk in skills or ():
        inv = sk.get("investigate") if isinstance(sk, Mapping) else None
        owners = inv.get("owners") if isinstance(inv, Mapping) else None
        for o in owners if isinstance(owners, list) else []:
            if isinstance(o, Mapping):
                out += [str(o.get(k)) for k in ("name", "person") if o.get(k)]
    return out


#: A word is a name only standing alone: one touching a path, file, repo, label, flag or code
#: identifier ("nginx/edge.conf", "example-org/edge", "edge-oncall", "edge_pool", "Edge.reload")
#: is an identifier and is left as it is.
_JOINERS = "/._-:@#=\\"
_TOKEN = re.compile(r"[A-Za-z][A-Za-z']*")


def _standalone(text: str, start: int, end: int) -> bool:
    before = text[start - 1] if start > 0 else " "
    after = text[end] if end < len(text) else " "
    if before.isalnum() or before in _JOINERS:
        return False
    if after.isalnum() or after in "/_-:@#=\\":
        return False
    if after == "." and end + 1 < len(text) and text[end + 1].isalnum():
        return False                      # "name.conf", "Edge.reload" — a period ending a
    return True                           # sentence is fine


def drop_names(text: str, hashes: Iterable[str], names: Iterable[str] = (),
               word: str = "a customer") -> str:
    """Replace the names of PEOPLE (whole words, standing alone) with ``word``. Never inside a
    path, repo, service, label value or code identifier (see ``_standalone``)."""
    text = str(text or "")
    hs = set(hashes or ())
    for n in names or ():
        n = str(n or "").strip()
        if len(n) <= 2:
            continue
        out, pos = [], 0
        for m in re.finditer(re.escape(n), text, flags=re.I):
            if _standalone(text, m.start(), m.end()):
                out += [text[pos:m.start()], word]
                pos = m.end()
        text = "".join(out) + text[pos:]
    if not hs:
        return text

    def one(m: "re.Match[str]") -> str:
        w = m.group(0)
        bare = re.sub(r"(?i)'s$", "", w)
        if not _standalone(text, m.start(), m.end()):
            return w
        return word if (name_hash(w) in hs or name_hash(bare) in hs) else w

    return _TOKEN.sub(one, text)


#: Tokens that only LOOK like a phone number or a bare number: dates and times (ISO or
#: "2026-12-09 08:35"), versions and release names (r2026.12, v1.2.3, 1.2.3). Kept intact
#: through the personal-data masks (#549 re-test: a date was masked as [PHONE]) and the
#: learnings' number masking ("r2026.12" became "r2<n>").
_KEEP = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?(?:UTC|Z))?\b"
    r"|\b[A-Za-z][A-Za-z_-]*\d[\w.-]*\d\b|\b[A-Za-z][A-Za-z_-]*\d\b"
    r"|\b[vV]\d+(?:\.\d+){1,3}(?:[-+][\w.]+)?\b"
    r"|(?<![\d.])\b\d+\.\d+(?:\.\d+)?(?:-[A-Za-z][\w.]*)?\b(?!\.\d)")
_SLOT = "\u2063K{}\u2063"


def protect(text: str) -> tuple[str, list[str]]:
    """``text`` with its dates, times, versions and release names swapped for placeholders."""
    kept: list[str] = []

    def one(m: "re.Match[str]") -> str:
        kept.append(m.group(0))
        return _SLOT.format(len(kept) - 1)

    return _KEEP.sub(one, str(text or "")), kept


def restore(text: str, kept: Sequence[str]) -> str:
    return re.sub("\u2063K(\\d+)\u2063", lambda m: kept[int(m.group(1))]
                  if int(m.group(1)) < len(kept) else "", text)


def line(text: str, *, hashes: Iterable[str] = (), names: Iterable[str] = ()) -> str:
    """A log line or ticket title, safe to keep: credentials, personal data, IPs (v4 and v6),
    session/request ids, long ids and known names masked. Dates, times, versions and release
    names are never mistaken for a phone number."""
    from ..services.redaction import redact

    shielded, kept = protect(str(text or ""))
    out = restore(redact(shielded)[0], kept)
    out = _IPV6_CAND.sub(_ipv6, out)
    out = _SESSION.sub(lambda m: f"{m.group(1)}=[ID]", out)
    out = _LONG_HEX.sub("[ID]", out)
    out = _LONG_B64.sub("[ID]", out)
    return drop_names(out, hashes, names, word="[NAME]")


def metric_free(text: str, metric_names: Iterable[str] = ()) -> str:
    out = str(text or "")
    for m in sorted({str(x) for x in metric_names or () if x}, key=len, reverse=True):
        out = re.sub(rf"(?<![\w-]){re.escape(m)}(?![\w-])", "a metric", out, flags=re.I)
    return _METRIC.sub("a metric", out)


def run_name_hashes(connection: Any, app_settings: Any, scope: Mapping[str, Any]) -> list[str]:
    """The name hashes for one run, recomputed in memory: the requesters and customers of the
    tickets in the run's window (re-read from its ticket sources) and the health skills' owners.
    Nothing is read from or written to the run folder."""
    from . import impact as im
    from .settings import VigilSettings

    skills = list((scope.get("health_model") or {}).get("skills") or [])
    names = skill_names(skills)
    try:
        follow = int(VigilSettings.from_dict(scope.get("settings") or {}).impact.follow_s)
        ctx = {"connection": connection, "app_settings": app_settings, "scope": scope}
        lo = int(scope["period"]["start"])
        hi = int(scope["period"]["end"]) + follow
        tickets, _notes = im.fetch(ctx, im.sources_for(ctx), lo, hi)
        names += [n for t in tickets for n in t.people()]
    except Exception:  # noqa: BLE001 — no tickets readable: the skill's names still apply
        pass
    return name_hashes(names)
