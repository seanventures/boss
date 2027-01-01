"""The Phase 0 exit gate, judged from the JSONL timeline alone (so a run can be re-judged later).

Each criterion is PASS, FAIL or NOT MEASURED (the reading it needs was never taken: never a
silent pass). The verdict is FAIL if any criterion failed, INCONCLUSIVE if none failed but one
could not be measured, else PASS.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

PASS, FAIL, NA = "PASS", "FAIL", "NOT MEASURED"


def load(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _crit(name: str, status: str, detail: str) -> dict[str, str]:
    return {"criterion": name, "status": status, "detail": detail}


def judge(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    meta = next((r for r in rows if r.get("kind") == "meta"), {})
    end = next((r for r in reversed(rows) if r.get("kind") == "end"), {})
    samples = [r for r in rows if r.get("kind") == "sample"]
    builds = [r for r in rows if r.get("kind") == "build"]
    previews = [r for r in rows if r.get("kind") == "preview"]
    drills = [r for r in rows if r.get("kind") == "drill"]
    harness = [r for r in rows if r.get("kind") == "harness"]
    out: list[dict[str, str]] = []

    # -- the harness stopped early (a start that fails the same way every time) ---------------
    aborted = next((r for r in harness if r.get("event") == "aborted"), None)
    if aborted:
        out.append(_crit("the harness kept starting builds", FAIL,
                         str(aborted.get("detail") or "aborted")[:300]))

    planned = float(meta.get("duration_s") or 0)
    if planned:
        ran = float(end.get("elapsed_s") or 0)
        out.append(_crit("ran the whole window",
                         PASS if end and ran >= planned * 0.98 else FAIL,
                         f"{ran / 3600:.2f} h of {planned / 3600:.2f} h"
                         + ("" if end else " (no end row: the harness was interrupted)")))
        expect = planned / float(meta.get("interval_s") or 60)
        out.append(_crit("sampled every interval", PASS if len(samples) >= 0.9 * expect else FAIL,
                         f"{len(samples)} samples of ~{int(expect)}"))

    # -- OOM ---------------------------------------------------------------------------------
    ooms, measured = [], False
    for s in samples:
        for name, c in (s.get("containers") or {}).items():
            if c.get("oom_killed") is not None or "oom_kill_delta" in c:
                measured = True
            if c.get("oom_killed") or (c.get("oom_kill_delta") or 0) > 0:
                ooms.append(f"{name}@{s.get('at')}")
        if (s.get("dmesg_oom_delta") or 0) > 0:
            ooms.append(f"kernel@{s.get('at')}")
    out.append(_crit("no OOM kills", NA if not measured else (FAIL if ooms else PASS),
                     ", ".join(sorted(set(ooms))[:8]) or "none in any sample"))

    # -- API worker kills --------------------------------------------------------------------
    lines = [s.get("worker_restart_lines") for s in samples]
    churn = sum((s.get("procs") or {}).get("new_worker_pids") or 0 for s in samples)
    api_restarts = max([((s.get("containers") or {}).get("api-1") or {}).get("restart_delta") or 0
                        for s in samples] or [0])
    if all(v is None for v in lines) and not any(s.get("procs") for s in samples):
        out.append(_crit("no API worker kills", NA, "neither the API log nor its processes were readable"))
    else:
        n = sum(v or 0 for v in lines)
        bad = n or churn or api_restarts
        out.append(_crit("no API worker kills", FAIL if bad else PASS,
                         f"{n} restart lines in the API log, {churn} new worker pids, "
                         f"{api_restarts} api container restarts"))

    # -- builds ------------------------------------------------------------------------------
    by: dict[str, int] = {}
    for b in builds:
        by[b.get("class") or "?"] = by.get(b.get("class") or "?", 0) + 1
    lost = [b for b in builds if b.get("class") in ("lost", "infra", "harness")]
    if not builds:
        out.append(_crit("no lost or infra-failed builds", NA if not planned else FAIL,
                         "no build finished"))
    else:
        out.append(_crit("no lost or infra-failed builds", FAIL if lost else PASS,
                         f"{len(builds)} builds: " + ", ".join(f"{k} {v}" for k, v in sorted(by.items()))
                         + ("; " + "; ".join(f"{b.get('run_id') or b.get('tag')}: {b.get('class')} "
                                             f"({(b.get('error') or b.get('detail') or b.get('phase') or '')[:80]})"
                                             for b in lost[:4]) if lost else "")))
        if by.get("product"):
            out.append(_crit("builds pass their own gates (scripted known-good app)",
                             FAIL, f"{by['product']} failed for the app's own reasons"))

    # -- previews ----------------------------------------------------------------------------
    if planned and meta.get("previews"):
        ok = sum(1 for p in previews if p.get("class") == "ok")
        bad = [p for p in previews if p.get("class") != "ok"]
        out.append(_crit("previews cycle", (PASS if ok and not bad else FAIL) if previews else FAIL,
                         f"{ok} ok of {len(previews)}"
                         + ("; " + "; ".join(f"{p.get('preview_id')}: {p.get('status')} {p.get('detail', '')[:60]}"
                                             for p in bad[:3]) if bad else "")))

    # -- orphans -----------------------------------------------------------------------------
    counts = [((s.get("procs") or {}).get("orphans"),
               (s.get("resources") or {}).get("sandbox_orphans")) for s in samples]
    readable = [max(a or 0, b or 0) for a, b in counts if a is not None or b is not None]
    if not readable:
        out.append(_crit("no orphaned processes", NA, "no process census was readable"))
    else:
        streak = worst = 0
        for n in readable:
            streak = streak + 1 if n else 0
            worst = max(worst, streak)
        final = readable[-1]
        # A reaper pass is minutes apart: an orphan seen in 3+ samples in a row was left behind.
        out.append(_crit("no orphaned processes", FAIL if final or worst >= 3 else PASS,
                         f"at the end {final}; longest run of samples with one: {worst}; "
                         f"max zombies {max((s.get('procs') or {}).get('zombies') or 0 for s in samples)}"))

    # -- memory level ------------------------------------------------------------------------
    levels = [(s.get("resources") or {}).get("level") for s in samples]
    seen = [lv for lv in levels if lv]
    if not seen:
        out.append(_crit("memory never critical (GET /v1/system/resources)", NA,
                         "the install does not serve /v1/system/resources"))
    else:
        crit = [s.get("at") for s in samples if (s.get("resources") or {}).get("level") == "critical"]
        elevated = sum(1 for lv in seen if lv == "elevated")
        out.append(_crit("memory never critical (GET /v1/system/resources)", FAIL if crit else PASS,
                         f"{len(crit)} critical, {elevated} elevated of {len(seen)} readings"
                         + (f"; first critical {crit[0]}" if crit else "")))

    # -- context (not gating) ----------------------------------------------------------------
    pg = [(s.get("pg") or {}).get("total") for s in samples if s.get("pg")]
    disk = [(s.get("disk") or {}).get("free_gb") for s in samples if s.get("disk")]
    swap = [(s.get("vm") or {}).get("swap_used_mb") for s in samples if s.get("vm")]
    context = {"pg_connections": {"first": pg[0], "max": max(pg), "last": pg[-1]} if pg else None,
               "disk_free_gb": {"min": min(disk), "last": disk[-1]} if disk else None,
               "vm_swap_used_mb": {"max": max(swap), "last": swap[-1]} if swap else None,
               "peak_rss_mb": _peaks(samples),
               # The owner's one-click consent for the soak project (driver.Driver.consent).
               "consent": [{k: r.get(k) for k in ("at", "project", "grant_id", "days", "agents")}
                           for r in harness if r.get("event") == "consent"] or None}
    if pg and pg[-1] > pg[0] + 10:
        out.append(_crit("database connections do not grow", FAIL,
                         f"{pg[0]} at the start, {pg[-1]} at the end (max {max(pg)})"))
    if disk and min(disk) < 5:
        out.append(_crit("disk never below 5 GB free", FAIL, f"min {min(disk)} GB"))

    # -- drills ------------------------------------------------------------------------------
    for d in drills:
        out.append(_crit(f"drill: {d.get('drill')}", PASS if d.get("passed") else FAIL,
                         str(d.get("detail") or "")[:300]))

    statuses = {c["status"] for c in out}
    verdict = FAIL if FAIL in statuses else ("INCONCLUSIVE" if NA in statuses or not out else PASS)
    return {"verdict": verdict, "criteria": out, "builds": by, "context": context,
            "meta": meta, "samples": len(samples)}


def _peaks(samples: list[dict[str, Any]]) -> dict[str, int]:
    peak: dict[str, int] = {}
    for s in samples:
        for name, c in (s.get("containers") or {}).items():
            v = c.get("rss_mb") if c.get("rss_mb") is not None else c.get("mem_mb")
            if isinstance(v, int):
                peak[name] = max(peak.get(name, 0), v)
    return dict(sorted(peak.items(), key=lambda kv: -kv[1])[:8])


def markdown(result: dict[str, Any], title: str = "BOSS Phase 0 soak") -> str:
    m = result.get("meta") or {}
    lines = [f"# {title}: {result['verdict']}", ""]
    if m:
        lines += [f"- mode `{m.get('mode')}`, {float(m.get('duration_s') or 0) / 3600:.2f} h planned, "
                  f"concurrency {m.get('concurrency')}, previews {'on' if m.get('previews') else 'off'}",
                  f"- install `{m.get('api_url')}` ({m.get('auth')}), containers `{m.get('prefix')}-*`, "
                  f"started {m.get('started_at')}", ""]
    lines += ["| Criterion | Result | Detail |", "|---|---|---|"]
    for c in result["criteria"]:
        lines.append(f"| {c['criterion']} | {c['status']} | {c['detail'].replace('|', '/')} |")
    ctx = result.get("context") or {}
    lines += ["", "## Context", "", f"- samples: {result.get('samples')}",
              f"- build outcomes: {result.get('builds') or {}}"]
    for k, v in ctx.items():
        lines.append(f"- {k}: {v}")
    return "\n".join(lines) + "\n"
