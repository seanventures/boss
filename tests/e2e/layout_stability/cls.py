"""THE LAYOUT STABILITY GUARD: nothing on a console page jumps while it fills in.

The report (operator, 2027-01-02, watching real recordings of the console): "many screens just
show loading, and content shakes" as panels arrive. A public product is judged in its first
seconds, and a page whose cards move under the pointer reads as broken even when every number on
it is right.

What this measures, in the browser the e2e walks already drive:

  * `install(context)` puts a PerformanceObserver for `layout-shift` on every page of the context
    before any of the page's own script runs (buffered, so the streamed first paint is counted);
  * `read(page)` is that page's Cumulative Layout Shift, scored the way Chrome scores it (the
    largest session window: shifts less than 1 s apart, a window at most 5 s long; shifts right
    after a person's input do not count), plus the elements that moved most, so a failure names
    what to fix;
  * `BUDGET` is the line a key page may not cross (0.1, Chrome's "good"); `TARGET` is what the
    console aims for on every key page (0.05).

Used by the core smoke's console walk (tests/e2e/core/smoke.py: every main page, every merge in
the laptop's queue) and by `run.py` here, the standalone walk of the key pages against a running
console. The scoring is pure (`score`) and unit tested (scripts/tests/test_layout_stability_budget.py).
"""
from __future__ import annotations

from typing import Any, Iterable

#: A key page over this fails the walk (Chrome's "good" CLS line).
BUDGET = 0.1
#: What every key page should score (console-no-jank, 2027-01-02).
TARGET = 0.05

INIT = r"""
(() => {
  if (window.__bossCls) return;
  const J = window.__bossCls = [];
  const name = (n) => {
    const e = n && (n.nodeType === 1 ? n : n.parentElement);
    if (!e) return '?';
    const own = e.getAttribute('data-testid');
    const near = own ? null : e.closest('[data-testid]');
    const cls = typeof e.className === 'string' ? e.className.split(/\s+/).filter(Boolean)[0] : '';
    return e.tagName.toLowerCase() + (own ? '#' + own : cls ? '.' + cls : '') +
      (near ? ' in #' + near.getAttribute('data-testid') : '');
  };
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        J.push({ t: e.startTime, v: e.value, input: !!e.hadRecentInput,
                 src: (e.sources || []).map((s) => name(s.node)).slice(0, 4) });
      }
    }).observe({ type: 'layout-shift', buffered: true });
  } catch (err) { window.__bossClsUnsupported = String(err); }
})();
"""


def install(context: Any) -> None:
    """Watch layout shifts on every page this Playwright context opens from now on."""
    context.add_init_script(INIT)


def score(shifts: Iterable[dict[str, Any]]) -> float:
    """Chrome's CLS: the largest session window of shifts not caused by input.

    A window holds shifts each less than 1 s after the one before, and spans at most 5 s."""
    best = cur = 0.0
    start = last = None
    for s in sorted((s for s in shifts if not s.get("input")), key=lambda s: float(s["t"])):
        t = float(s["t"])
        if start is None or t - last >= 1000 or t - start >= 5000:
            cur, start = 0.0, t
        cur += float(s["v"])
        last = t
        best = max(best, cur)
    return round(best, 4)


def movers(shifts: Iterable[dict[str, Any]], n: int = 3) -> list[tuple[str, float]]:
    """The elements that moved most (their share of every shift they were in)."""
    total: dict[str, float] = {}
    for s in shifts:
        if s.get("input"):
            continue
        src = s.get("src") or ["?"]
        for who in src:
            total[who] = total.get(who, 0.0) + float(s["v"]) / len(src)
    return sorted(((k, round(v, 4)) for k, v in total.items()), key=lambda kv: -kv[1])[:n]


def read(page: Any) -> dict[str, Any]:
    """This page's CLS so far: {cls, shifts, movers, supported}."""
    got = page.evaluate("() => ({ s: window.__bossCls || null, no: window.__bossClsUnsupported || null })") or {}
    shifts = got.get("s")
    if shifts is None:
        return {"cls": None, "shifts": 0, "movers": [], "supported": False}
    return {"cls": score(shifts), "shifts": len(shifts), "movers": movers(shifts), "supported": True}


def verdict(name: str, r: dict[str, Any], budget: float = BUDGET) -> str:
    """'' when the page is within budget (or the browser cannot measure), else what moved."""
    if not r.get("supported") or r.get("cls") is None:
        return ""
    if r["cls"] <= budget:
        return ""
    moved = ", ".join(f"{who} {v:g}" for who, v in r.get("movers") or [])
    return f"{name}: layout shift (CLS) {r['cls']:g}, over the {budget:g} budget; moved most: {moved or 'unknown'}"
