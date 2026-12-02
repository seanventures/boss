"""NO AGENT CHANGE MAY LOOSEN A SECURITY SETTING THE INPUT HAD (laptop chain 2026-12-02, P0).

A follow-up build of the corrected tenant file (crun_d2093d29) rewrote the partner's correct
CORS — `allow_origins: ["https://dashboard.lumenpay.example"]` with credentials — to
`allow_origins: ["*"]`. A merge-time flag is too late: the branch already held the looser file.
So the BUILD refuses it, the way enforce_autofix refuses a person's finding: every commit of the
contract's target (first build, repair, follow-up — they inherit the lineage's contract) is
compared with the INPUT the run was given, and a change that loosens a security setting is put
back, unless the person's brief asks for it.

`loosens(key_path, old, new)` is the one rule, over parsed YAML/JSON values:

* CORS origins widened (a wildcard, or an origin the input did not allow); credentials turned on;
* a URL moved to a weaker scheme or a TLS flag turned away from verification (the inverse of
  validators.hardening);
* a rate limit or a size cap raised, or removed from a block that still exists;
* an auth setting removed or set to none, a scope dropped;
* a secret reference (`*_ref`) replaced by an inline value.

Removing a whole surface (a route and everything under it) is never a loosening.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Optional, Sequence

logger = logging.getLogger(__name__)

def norm_key(key: Any) -> str:
    """One spelling of a setting's name: camelCase and kebab-case to snake_case, lower case, the
    last word singular — `allowOrigins`, `allow-origins`, `allow_origin` and `cors.origin`'s
    `origin` all read `allow_origin` / `origin` (PR #439 review)."""
    k = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", str(key or "")).replace("-", "_").lower()
    k = re.sub(r"_+", "_", k).strip("_")
    head, _, last = k.rpartition("_")
    if len(last) > 3 and last.endswith("s") and not last.endswith("ss"):
        last = last[:-1]
    return f"{head}_{last}" if head else last


def _norm_set(*names: str) -> frozenset:
    return frozenset(norm_key(n) for n in names)


_ORIGIN_KEYS = _norm_set("allow_origins", "allowed_origins", "origins", "cors_origins",
                         "access_control_allow_origin")
_CREDENTIAL_FLAGS = _norm_set("allow_credentials", "credentials")
_LIMIT_KEYS = _norm_set("rps", "burst", "max_body_bytes", "max_request_bytes",
                        "max_connections", "requests_per_second", "requests_per_minute",
                        "limit")
_LIMIT_BLOCKS = _norm_set("rate_limit", "ratelimit", "limits")
_SECRET_VALUE_KEYS = re.compile(r"(?i)(api_?key|token|secret|password|passwd|credential)s?$")
_NONE_WORDS = {"none", "off", "disabled", "anonymous", "public", ""}

#: A REQUEST FOR A LOOSER SETTING NAMES THAT SETTING IN THE SAME SENTENCE (PR #439 review: a
#: stray "origin" and an "increase" anywhere in a brief must never unlock a wildcard). One
#: pattern per kind of setting; the brief is read sentence by sentence.
_ASKS = {
    "origin": re.compile(r"(?i)\b(?:(?:allow|accept|permit|open (?:up )?)\s+(?:any|all|every)"
                         r"\s+(?:cors\s+)?origins?|wildcard\s+(?:cors\s+)?origins?|"
                         r"(?:allow|add)\s+(?:the\s+)?origin\s+\S+|origins?\s*(?:to|=|:)\s*\*)"),
    "credential": re.compile(r"(?i)\b(?:turn on|enable|allow|keep)\s+(?:cors\s+)?credentials\b"),
    "limit": re.compile(r"(?i)\b(?:raise|increase|lift|remove|drop)\s+(?:the\s+)?(?:\w+\s+){0,2}"
                        r"(?:rate[ _-]?limits?|rps|burst|size cap|body (?:size|limit)|"
                        r"max_body_bytes|limits?)\b"),
    "auth": re.compile(r"(?i)\b(?:remove|disable|turn off|drop)\s+(?:the\s+)?(?:\w+\s+)?"
                       r"(?:auth|authentication|jwt|scopes?)\b"),
    "transport": re.compile(r"(?i)\b(?:allow|use|switch to)\s+(?:plain\s+)?http\b|"
                            r"\bdisable\s+(?:tls|certificate|verification)\b"),
}


def _kind_of(change: dict) -> Optional[str]:
    leaf = norm_key(str(change.get("key") or "").rsplit(".", 1)[-1])
    why = str(change.get("why") or "")
    if leaf in _ORIGIN_KEYS or "origin" in why:
        return "origin"
    if leaf in _CREDENTIAL_FLAGS or "credentials" in why:
        return "credential"
    if "limit" in why:
        return "limit"
    if "auth" in why or "scope" in why:
        return "auth"
    if "transport" in why:
        return "transport"
    return None                    # a secret ref inlined: no brief unlocks it


Path = tuple


def _flatten(node: Any, path: Path = ()) -> dict:
    """{key path: leaf} — a list of scalars is one leaf; a list of mappings is keyed by each
    element's identity (`path`, `name`, `id`, `host`), else its index."""
    out: dict = {}
    if isinstance(node, dict):
        for k, v in node.items():
            out.update(_flatten(v, path + (str(k),)))
        if not node:
            out[path] = {}
    elif isinstance(node, list) and node and all(isinstance(x, dict) for x in node):
        for i, item in enumerate(node):
            ident = next((f"{key}={item[key]}" for key in ("path", "name", "id", "host")
                          if isinstance(item.get(key), (str, int))), f"#{i}")
            out.update(_flatten(item, path + (ident,)))
    else:
        out[path] = node
    return out


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def loosens(key_path: Sequence[str], old: Any, new: Any, *, removed: bool = False) -> Optional[str]:
    """Why changing `key_path` from `old` to `new` (or removing it, `removed`) loosens a security
    setting, or None. The ONE rule (module note)."""
    from . import validators as _v

    raw_leaf = str(key_path[-1] if key_path else "")
    leaf = norm_key(raw_leaf)
    parents = {norm_key(p) for p in key_path[:-1]}
    if leaf in _ORIGIN_KEYS:
        if removed:
            return None
        olds = set(old if isinstance(old, list) else [old]) - {None}
        news = set(new if isinstance(new, list) else [new]) - {None}
        if "*" in news and "*" not in olds:
            return "a wildcard origin the input did not allow"
        added = sorted(str(x) for x in news - olds)
        if added and "*" not in olds:
            return f"an origin the input did not allow ({', '.join(added[:3])})"
        return None
    if leaf in _CREDENTIAL_FLAGS and not removed:
        if old is False and new is True:
            return "credentials turned on"
        return None
    if leaf in _LIMIT_KEYS or parents & _LIMIT_BLOCKS:
        if removed:
            return "a limit removed"
        a, b = _num(old), _num(new)
        if a is not None and b is not None and b > a:
            return f"a limit raised ({old} → {new})"
        return None
    if not removed and isinstance(old, (str, bool)) and isinstance(new, (str, bool)):
        o = str(old).lower() if isinstance(old, bool) else str(old)
        n = str(new).lower() if isinstance(new, bool) else str(new)
        if _v.hardening(f"{leaf}: {n}", f"{leaf}: {o}"):
            return "a weaker transport setting (the reverse of a hardening)"
    if "auth" in parents or leaf == "auth":
        if _SECRET_VALUE_KEYS.search(raw_leaf) or _SECRET_VALUE_KEYS.search(leaf):
            return None                       # an inline secret removed: never a loosening
        if removed:
            return "an auth setting removed"
        if leaf == "type" and str(new or "").strip().lower() in _NONE_WORDS:
            return "authentication turned off"
        if leaf == "scope" and isinstance(old, list):
            dropped = [s for s in old if s not in (new if isinstance(new, list) else [])]
            if dropped:
                return f"a required scope dropped ({', '.join(map(str, dropped[:3]))})"
    return None


def _ref_inlined(old_flat: dict, new_flat: dict) -> list[dict]:
    """A secret reference (`<x>_ref`) replaced by an inline secret in the same block."""
    out = []
    for path in old_flat:
        leaf = norm_key(path[-1]) if path else ""
        if not leaf.endswith("_ref") or path in new_flat:
            continue
        parent = path[:-1]
        inline = [p for p in new_flat if p[:-1] == parent and p not in old_flat
                  and _SECRET_VALUE_KEYS.search(str(p[-1]))]
        if inline:
            out.append({"key": ".".join(path), "why": "a secret reference replaced by an inline "
                                                     "value"})
    return out


def _alive(path: Path, new_flat: dict) -> bool:
    """The block that held `path` still exists in the new file (so its removal is a loosening of
    a surface that stays, never the removal of the whole surface)."""
    parent = path[:-1]
    if not parent:
        return True
    return any(p[:len(parent)] == parent for p in new_flat)


def loosenings(input_text: Optional[str], out_text: Optional[str], path: str,
               brief: Optional[str] = None) -> list[dict]:
    """[{key, old, new, why}] — every security setting the output loosens against the input
    (`loosens`), less the ones the person's brief asks for. [] when either does not parse."""
    from .input_fidelity import parse

    try:
        old_flat = _flatten(parse(input_text, path))
        new_flat = _flatten(parse(out_text, path))
    except Exception:  # noqa: BLE001 — not structured data: nothing judged here
        return []
    found: list[dict] = []
    for p, old in old_flat.items():
        if p in new_flat:
            new = new_flat[p]
            if new == old:
                continue
            why = loosens(p, old, new)
        elif _alive(p, new_flat):
            why, new = loosens(p, old, None, removed=True), None
        else:
            continue
        if why:
            found.append({"key": ".".join(p), "old": old, "new": new, "why": why})
    for p, new in new_flat.items():
        if p not in old_flat and norm_key(p[-1] if p else "") in _ORIGIN_KEYS:
            why = loosens(p, [], new)
            if why and _alive(p, old_flat):
                found.append({"key": ".".join(p), "old": None, "new": new, "why": why})
    found += _ref_inlined(old_flat, new_flat)
    return [f for f in found if not asked_by_brief(f, brief)]


def asked_by_brief(change: dict, brief: Optional[str]) -> bool:
    """The person's brief asks for THIS looser setting: one sentence of it asks, in words, for a
    looser setting of this kind (`allow any origin`, `raise the rate limit to 100`). A word for
    the setting here and a word for loosening there is not a request (PR #439 review)."""
    kind = _kind_of(change)
    if not kind or not brief:
        return False
    pattern = _ASKS[kind]
    return any(pattern.search(sentence) for sentence in re.split(r"[.;!?\n]+", str(brief)))


def refuse(input_text: str, out_text: str, path: str, brief: Optional[str] = None,
           *, rounds: int = 40) -> tuple[str, list[dict]]:
    """(the output with every hunk that loosens a setting put back to the input's lines, what
    was refused). A hunk is put back when doing so removes a loosening; every other change
    stays. Never raises: on any failure the output is returned as is with nothing refused."""
    from .input_fidelity import refused_text
    from . import validators as _v

    try:
        current = loosenings(input_text, out_text, path, brief)
        if not current:
            return out_text, []
        refused = list(current)
        text_ = out_text
        for _ in range(rounds):
            if not current:
                break
            improved = False
            for h in _v.hunks(input_text, text_):
                candidate = refused_text(input_text, text_,
                                         {(h["id"], k) for k, _o, _n in _v._pairs(h)})
                after = loosenings(input_text, candidate, path, brief)
                if len(after) < len(current):
                    text_, current, improved = candidate, after, True
                    break
            if not improved:
                break
        return text_, refused
    except Exception:  # noqa: BLE001
        logger.info("security_loosening: not applied", exc_info=True)
        return out_text, []


def violation(found: Iterable[dict], target: str) -> Optional[dict]:
    """The input-fidelity violation a build's check reports for loosened settings."""
    items = list(found)
    if not items:
        return None
    said = "; ".join(f"`{f['key']}`: {f['why']}" for f in items[:6])
    return {"code": "security_loosened", "message": (
        f"`{target}` loosens a security setting the input had, which the brief does not ask "
        f"for ({said}). BOSS put the input's setting back; keep it.")}
