"""The perf_budget tier's judgement, with no stack, browser or database: the budgets file, route
folding, percentiles, the verdict per item and the table of the slowest. run.py feeds it samples.

Kept pure so the tier's own unit test (scripts/tests/test_perf_budget_tier.py) proves that a slow
page or route FAILS and a known one is reported, not hidden, without booting anything.
"""
from __future__ import annotations

import math
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

BUDGETS_FILE = Path(__file__).resolve().parent / "budgets.yaml"


@dataclass
class Budgets:
    page_ms: float = 2500.0
    api_p95_ms: float = 400.0
    pages: dict[str, float] = field(default_factory=dict)
    routes: dict[str, float] = field(default_factory=dict)
    known: dict[str, str] = field(default_factory=dict)

    def for_page(self, name: str) -> float:
        return float(self.pages.get(name, self.page_ms))

    def for_route(self, route: str) -> float:
        return float(self.routes.get(route, self.api_p95_ms))


def load_budgets(path: Path = BUDGETS_FILE) -> Budgets:
    import yaml

    raw = yaml.safe_load(path.read_text()) or {}
    defaults = raw.get("defaults") or {}

    def numbers(section: Any, key: str) -> dict[str, float]:
        out: dict[str, float] = {}
        for name, value in (section or {}).items():
            if isinstance(value, dict):
                value = value.get(key)
            if value is None:
                raise ValueError(f"{path.name}: {name} names no {key}")
            out[str(name)] = float(value)
        return out

    return Budgets(page_ms=float(defaults.get("page_ms", 2500)),
                   api_p95_ms=float(defaults.get("api_p95_ms", 400)),
                   pages=numbers(raw.get("pages"), "page_ms"),
                   routes=numbers(raw.get("routes"), "api_p95_ms"),
                   known={str(k): str(v) for k, v in (raw.get("known") or {}).items()})


# ---- routes -------------------------------------------------------------------------------------

_ID_SEGMENT = re.compile(
    r"""^(?:
        [0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}   # a uuid
      | [0-9a-f]{12,}                                                  # a hex id or sha
      | \d+                                                            # a number
      | [a-z]{2,8}_[A-Za-z0-9_]*\d[A-Za-z0-9_]*                        # a prefixed id: ctr_7f3a, dec_12
    )$""", re.X)


def route_of(url: str, known_ids: Iterable[str] = ()) -> str:
    """`GET /v1/projects/{id}/overview` for `http://x/v1/projects/boss-dogfood/overview?a=1`: the
    path without its query, every segment that is an id (or one of `known_ids`: a project id such
    as boss-dogfood has no digit to give it away) folded to {id}."""
    path = urllib.parse.urlsplit(url).path or "/"
    ids = {str(i) for i in known_ids if i}
    parts = []
    for seg in path.split("/"):
        plain = urllib.parse.unquote(seg)
        parts.append("{id}" if seg and (plain in ids or _ID_SEGMENT.match(plain)) else seg)
    return "/".join(parts)


def is_read_api(url: str, origin: str) -> bool:
    """A read the console makes of BOSS's data: same origin, under /v1/ or the console's /api/
    proxies. Streams (server-sent events) never end, so they are not timed."""
    if not url.startswith(origin.rstrip("/") + "/"):
        return False
    path = urllib.parse.urlsplit(url).path
    if not (path.startswith("/v1/") or path.startswith("/api/")):
        return False
    return not re.search(r"(^|/)(stream|events/stream|sse|live)(/|$)", path)


# ---- numbers ------------------------------------------------------------------------------------

def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile (p95 of 20 samples is the 19th): no interpolation, so a reported
    p95 is always a time that really happened."""
    if not values:
        return math.nan
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def median(values: list[float]) -> float:
    return percentile(values, 50)


# ---- the verdict --------------------------------------------------------------------------------

@dataclass
class Item:
    kind: str                 # page | api
    name: str                 # page name, or "GET <route>"
    passname: str             # idle | load
    value_ms: float           # the judged number: a page's median, a route's p95
    budget_ms: float
    samples: int
    worst_ms: float
    note: str = ""
    status: str = ""          # PASS | FAIL | KNOWN-OVER | NO-DATA

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"

    @property
    def over(self) -> bool:
        return not math.isnan(self.value_ms) and self.value_ms > self.budget_ms


def judge_page(name: str, passname: str, loads_ms: list[float], budgets: Budgets,
               note: str = "") -> Item:
    value = median(loads_ms) if loads_ms else math.nan
    return Item("page", name, passname, value, budgets.for_page(name), len(loads_ms),
                max(loads_ms) if loads_ms else math.nan, note)


def judge_route(route: str, passname: str, samples_ms: list[float], budgets: Budgets,
                note: str = "") -> Item:
    value = percentile(samples_ms, 95) if samples_ms else math.nan
    return Item("api", f"GET {route}", passname, value, budgets.for_route(route), len(samples_ms),
                max(samples_ms) if samples_ms else math.nan, note)


def verdict(items: list[Item], budgets: Budgets) -> tuple[int, list[str]]:
    """Set each item's status; returns (exit code, the lines to print about known items).
    An over-budget item fails unless its key is in `known`; a known item under budget passes,
    with a loud line to take it off the list. A page that never loaded (NaN) fails."""
    notes: list[str] = []
    failed = False
    for it in items:
        known = budgets.known.get(it.key)
        if math.isnan(it.value_ms):
            it.status = "KNOWN-OVER" if known else "NO-DATA"
            failed = failed or not known
        elif it.over:
            it.status = "KNOWN-OVER" if known else "FAIL"
            failed = failed or not known
        else:
            it.status = "PASS"
            if known:
                notes.append(f"{it.key} ({it.passname}) is listed as KNOWN in budgets.yaml but came in at "
                             f"{it.value_ms:.0f} ms, under its {it.budget_ms:.0f} ms budget: take it off the list")
    return (1 if failed else 0), notes


def table(items: list[Item], limit: Optional[int] = None) -> str:
    """The slowest first, by how far over (or near) its budget each is."""
    def ratio(it: Item) -> float:
        return (it.value_ms / it.budget_ms) if it.budget_ms and not math.isnan(it.value_ms) else math.inf
    rows = sorted(items, key=ratio, reverse=True)[:limit]
    head = f"{'STATUS':<11} {'PASS':<5} {'KIND':<5} {'VALUE':>8} {'BUDGET':>7} {'WORST':>8} {'N':>4}  ITEM"
    lines = [head, "-" * len(head)]
    for it in rows:
        val = "—" if math.isnan(it.value_ms) else f"{it.value_ms:.0f}ms"
        worst = "—" if math.isnan(it.worst_ms) else f"{it.worst_ms:.0f}ms"
        label = "median" if it.kind == "page" else "p95"
        lines.append(f"{it.status or '?':<11} {it.passname:<5} {it.kind:<5} {val:>8} "
                     f"{it.budget_ms:>5.0f}ms {worst:>8} {it.samples:>4}  {it.name} ({label})"
                     + (f"  [{it.note}]" if it.note else ""))
    return "\n".join(lines)
