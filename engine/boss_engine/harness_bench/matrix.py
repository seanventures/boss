"""THE TEMPLATE A/B MATRIX (BOSSAPP-1579, T16): fixture x arm x model x repeat, its spend
estimate, and the per-place, per-model decision table.

    bench/harness/templates_ab.yaml   the matrix: tasks, arms, model lanes (+ prices and the
                                      per-build token profile the estimate uses), repeats,
                                      staffing pools, review keys, the decision rule
    arms.py                           what each arm puts in front of the model
    scripts/harness-bench ab          runs it (estimate | dry-run on the scripted engine | real)

Every build is a normal harness-bench task run (run_task: the governed pipeline, the held
acceptance checks, the quality measures), stored as one harness_bench run per (model, arm), so
the comparison of an arm with A is compare.compare under the suite's own noise rules. Nothing
here decides on a difference inside its noise band.

THE DECISION, per model and per place (`decide`):

* An arm's GAIN is its hidden-acceptance pass rate minus A's, in percentage points (pp), over
  complete passes. It counts only when STRICTLY larger than its noise band:
      band = max(abs_floor_pp, 100 / tasks, k_stdev x the larger per-pass stdev)
  The `100 / tasks` term is in code: one task flipping is never a gain.
* THE ONE COST RULE: a gain is worth it when the added cost per build is at most
  `max_usd_per_pp` per point gained (where no dollar figure is known, the added input tokens at
  most `max_tokens_per_pp`). The suite's cost and wall-time guards are NOT applied again here;
  only a quality guard (the success rate) worse beyond noise vetoes an arm.
* Run time: keep the better of B and C when it is worth it, unless its token-matched
  project-context arm (DB for B, DC for C) beats it beyond the noise, then "use project context
  instead"; a context arm worth it alone is also "use project context instead"; otherwise drop.
* Design time: keep S (build-agent staffing) when it is worth it, otherwise drop. The design
  panel's seats are not measured.
* Fewer than MIN_KEEP_REPEAT passes never says "keep": it says "provisional keep ... re-run at
  N>=5".
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from .arms import ARM_INFO, ARMS, BASELINE, CONTEXT_FOR, DESIGN_TIME, RUN_TIME
from .compare import compare, stats
from .suite import SUITE_DIR

DEFAULT_MATRIX = SUITE_DIR / "templates_ab.yaml"
#: The fewest passes a "keep" may rest on; fewer is a provisional keep.
MIN_KEEP_REPEAT = 5


class MatrixError(ValueError):
    """The matrix file is wrong, said in words."""


# ── the matrix file ──────────────────────────────────────────────────────────────────────────

def load_matrix(path: Optional[Path] = None) -> dict[str, Any]:
    p = Path(path or DEFAULT_MATRIX)
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    errors = []
    for key in ("tasks", "arms", "models", "repeat", "staffing", "decision"):
        if key not in raw:
            errors.append(f"missing {key!r}")
    bad = [a for a in raw.get("arms") or [] if a not in ARMS]
    if bad:
        errors.append(f"unknown arm(s) {bad}: one of {', '.join(ARMS)}")
    if BASELINE not in (raw.get("arms") or []):
        errors.append(f"the arms must include the baseline {BASELINE}")
    names = [m.get("name") for m in raw.get("models") or []]
    if len(set(names)) != len(names) or not all(names):
        errors.append("every model lane needs a unique name")
    for m in raw.get("models") or []:
        for k in ("engine", "price_model", "per_build"):
            if not m.get(k):
                errors.append(f"model {m.get('name')!r}: missing {k}")
    if int(raw.get("repeat") or 0) < 1:
        errors.append("repeat must be at least 1")
    if errors:
        raise MatrixError(f"{p}: " + "; ".join(errors))
    raw["_path"] = str(p)
    return raw


def pick(items: list[Any], spec: Optional[str], key=lambda x: x) -> list[Any]:
    """`spec` = comma-separated names out of `items` (all when empty). Unknown names refused."""
    if not spec:
        return list(items)
    wanted = [s.strip() for s in spec.split(",") if s.strip()]
    known = {key(i): i for i in items}
    missing = [w for w in wanted if w not in known]
    if missing:
        raise MatrixError(f"not in the matrix: {', '.join(missing)} (have {', '.join(known)})")
    return [known[w] for w in wanted]


# ── the estimate (runs nothing) ──────────────────────────────────────────────────────────────

def price(price_model: str, provider: str = "") -> tuple[float, float, bool]:
    """(input $/Mtok, output $/Mtok, known) from BOSS's own table (openai_adapter); never a fetch."""
    from ..services.openai_adapter import price_for_model

    return price_for_model(price_model, provider=provider)


def build_cost(profile: dict[str, Any], in_price: float, out_price: float, *,
               extra_in: float = 0.0) -> float:
    """USD for one build. Of the input tokens, `cache_share` is read from the prompt cache
    (0.1x the input rate) and `cache_write_share` is written to it (1.25x: Anthropic's 5-minute
    write rate); the rest pays the input rate. Output pays the output rate. A lane with no cache
    (both shares 0) pays full price for every input token."""
    tin = float(profile.get("tokens_in") or 0) + extra_in
    read = tin * float(profile.get("cache_share") or 0.0)
    write = tin * float(profile.get("cache_write_share") or 0.0)
    plain = max(0.0, tin - read - write)
    return ((plain + read * 0.1 + write * 1.25) * in_price
            + float(profile.get("tokens_out") or 0) * out_price) / 1e6


def estimate(matrix: dict[str, Any], *, lanes: list[dict[str, Any]], arms: list[str],
             tasks: list[str], repeat: int, block_tokens: dict[tuple[str, str], int],
             block_sha256: Optional[dict[tuple[str, str], str]] = None,
             budget_usd: Optional[float] = None,
             staffing: Optional[dict[str, dict[str, Any]]] = None,
             skip: Optional[set[tuple[str, str]]] = None) -> dict[str, Any]:
    """Expected spend per model and arm: builds x (the lane's per-build token profile + the arm's
    text resent on every turn) x the lane's prices, plus the staffing judgment. `block_tokens[(task,
    arm)]` is the arm's text as the plans measured it. `staffing[task]` is the task's picks
    ({build, review, staffed_role, cost_usd_micros}): the picks are part of the plan, so they
    are in the spend key, and the judgment's cost (one model call per task, what it cost when it
    was made; the run reuses the kept pick) is in the total. `skip` holds the (task, arm) cells
    that are A byte for byte (no template fit): they are not built, so not priced. Runs nothing
    itself."""
    rows = []
    for lane in lanes:
        prof = lane["per_build"]
        inp, outp, known = price(lane["price_model"], lane.get("provider") or "")
        turns = float(prof.get("turns") or prof.get("model_calls") or 1)
        for arm in arms:
            usd = tokens_in = 0.0
            cells = [t for t in tasks if (t, arm) not in (skip or set())]
            for task in cells:
                extra = float(block_tokens.get((task, arm), 0)) * turns
                usd += build_cost(prof, inp, outp, extra_in=extra) * repeat
                tokens_in += (float(prof.get("tokens_in") or 0) + extra) * repeat
            builds = len(cells) * repeat
            rows.append({"model": lane["name"], "arm": arm, "builds": builds,
                         "tokens_in": int(tokens_in),
                         "tokens_out": int(float(prof.get("tokens_out") or 0) * builds),
                         "usd": round(usd, 2), "price_known": known,
                         "wall_min": round(float(prof.get("wall_min") or 0) * builds, 1)})
    picks = {t: {k: (staffing or {}).get(t, {}).get(k)
                 for k in ("build", "review", "staffed_role", "cost_usd_micros")}
             for t in tasks if t in staffing} if staffing else {}
    staffing_usd = round(sum(int(p.get("cost_usd_micros") or 0) for p in picks.values()) / 1e6, 4)
    total = round(sum(r["usd"] for r in rows) + staffing_usd, 2)
    plan = {"matrix": matrix.get("matrix"), "version": matrix.get("version"), "tasks": tasks,
            "arms": arms, "repeat": repeat,
            "lanes": [{k: lane.get(k) for k in ("name", "engine", "model", "price_model",
                                                "per_build")} for lane in lanes],
            "total_usd": total, "budget_usd": budget_usd, "staffing": picks,
            "skip": sorted(f"{t}/{a}" for t, a in (skip or set())),
            # The text itself: a changed template, context or prompt shape is a new plan.
            "blocks": {f"{t}/{a}": h for (t, a), h in sorted((block_sha256 or {}).items())}}
    key = hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest()[:12]
    return {"rows": rows, "total_usd": total, "builds": sum(r["builds"] for r in rows),
            "staffing_usd": staffing_usd, "staffing_calls": len(picks),
            "skipped": sorted(f"{t}/{a}" for t, a in (skip or set()) if a in arms and t in tasks),
            "wall_hours": round(sum(r["wall_min"] for r in rows) / 60, 1), "spend_key": key,
            "per_model": {lane["name"]: round(sum(r["usd"] for r in rows
                                                  if r["model"] == lane["name"]), 2)
                          for lane in lanes}}


def render_estimate(est: dict[str, Any], arms: list[str]) -> str:
    models = list(est["per_model"])
    lines = [f"{'model':<12}" + "".join(f"{a:>10}" for a in arms) + f"{'total':>11}"]
    for m in models:
        cells = {r["arm"]: r for r in est["rows"] if r["model"] == m}
        lines.append(f"{m:<12}" + "".join(f"{'$' + format(cells[a]['usd'], '.2f'):>10}"
                                          for a in arms)
                     + f"{'$' + format(est['per_model'][m], '.2f'):>11}")
    unknown = sorted({r["model"] for r in est["rows"] if not r["price_known"]})
    if est.get("skipped"):
        lines.append("not built (no template fit: the arm is A byte for byte on these tasks): "
                     + ", ".join(est["skipped"]))
    if est.get("staffing_calls"):
        lines.append(f"staffing judgment: {est['staffing_calls']} model call(s), one per task, "
                     f"${est.get('staffing_usd', 0):.4f} (in the total; the run reuses the "
                     "kept picks, so it asks no more)")
    lines.append(f"total ${est['total_usd']:.2f} for {est['builds']} builds, about "
                 f"{est['wall_hours']} hours of builds run one at a time")
    if unknown:
        lines.append(f"no listed price for {', '.join(unknown)}: priced at BOSS's default "
                     "estimate, so treat those cells as a guess")
    lines.append(f"spend key {est['spend_key']}: a real run needs --approve-spend "
                 f"{est['spend_key']} and the same --budget-usd (the operator's approval of "
                 "exactly this plan, its text and its budget)")
    return "\n".join(lines)


# ── the measures per arm ─────────────────────────────────────────────────────────────────────

def _complete_passes(results: list[dict[str, Any]], tasks: list[str]) -> dict[int, dict[str, dict]]:
    passes: dict[int, dict[str, dict]] = {}
    for r in results:
        if r.get("task_id") in tasks and not r.get("skipped"):
            passes.setdefault(int(r.get("iteration") or 1), {})[r["task_id"]] = r
    return {p: rows for p, rows in passes.items() if set(rows) == set(tasks)}


def acceptance_rates(results: list[dict[str, Any]], tasks: list[str]) -> list[float]:
    """The hidden-acceptance pass rate of each complete pass."""
    out = []
    for _, rows in sorted(_complete_passes(results, tasks).items()):
        out.append(sum(1 for t in tasks
                       if (rows[t].get("components") or {}).get("acceptance_passed")) / len(tasks))
    return out


def findings_totals(results: list[dict[str, Any]]) -> dict[str, Any]:
    keyed = [r for r in results if (r.get("t16") or {}).get("review_true") is not None]
    return {"findings": sum(int((r.get("t16") or {}).get("review_findings") or 0) for r in results),
            "true": sum(int(r["t16"]["review_true"]) for r in keyed) if keyed else None,
            "false": sum(int(r["t16"]["review_false"]) for r in keyed) if keyed else None,
            "keyed_builds": len(keyed), "builds": len(results)}


#: Stages whose call RESUMES (forks) another stage's session, which already holds the arm's
#: text: the UI quality pass goes on in the implementer's session (BOSSAPP-1513), so its own
#: prompt need not repeat the text. Only on an engine without sessions does it start fresh.
RESUMES = {"quality": "implement"}


def injection_check(base: list[dict[str, Any]], cand: list[dict[str, Any]], *,
                    exact: bool = True) -> dict[str, Any]:
    """Which pipeline stages carried the arm's text, from the input tokens each stage sent (mean
    per build) against A's: `carried` is how many of the stage's calls the rise accounts for at
    the arm's block size. A stage whose later calls RESUME the same session (an implement repair
    round) sends the text once and keeps it in the session, so it can carry fewer than its calls.
    A stage that carried none is `missed`. Exact on the scripted engine (its prompt tokens are the
    prompt's length / 4); indicative on a real one."""
    def per_stage(results):
        acc: dict[str, list[tuple[float, float]]] = {}
        for r in results:
            for stage, st in ((r.get("calls") or {}).get("by_stage") or {}).items():
                acc.setdefault(stage, []).append((float(st.get("tokens_in") or 0),
                                                  float(st.get("calls") or 0)))
        return {s: (sum(t for t, _ in v) / len(v), sum(c for _, c in v) / len(v))
                for s, v in acc.items()}

    blocks = [int((r.get("t16") or {}).get("block_tokens") or 0) for r in cand]
    block = sum(blocks) / len(blocks) if blocks else 0
    b, c = per_stage(base), per_stage(cand)
    if block <= 0:
        # An arm with no text (S) must send exactly A's prompts: any difference is a leak. Only
        # the scripted engine's token counts are exact (its prompt tokens are the prompt's
        # length / 4); on a real engine the sizes vary run to run, so it is not judged there.
        if not exact:
            return {"block_tokens": 0, "stages": {}, "missed": [], "text_free": None,
                    "leaked": []}
        leaked = sorted(s for s in c if s in b and abs(c[s][0] - b[s][0]) > 0.5)
        return {"block_tokens": 0, "stages": {}, "missed": [], "text_free": not leaked,
                "leaked": leaked}
    stages = {s: {"calls": round(c[s][1], 2),
                  "carried": round(max(0.0, (c[s][0] - b[s][0]) / block), 2)}
              for s in sorted(c) if s in b}
    resumed = sorted(s for s, v in stages.items()
                     if v["carried"] < 0.8 and RESUMES.get(s) in stages
                     and stages[RESUMES[s]]["carried"] >= 0.8)
    return {"block_tokens": round(block), "stages": stages, "resumed": resumed,
            "missed": sorted(s for s, v in stages.items()
                             if v["carried"] < 0.8 and s not in resumed)}


# ── the decision ─────────────────────────────────────────────────────────────────────────────

def arm_vs_base(base: dict[str, Any], cand: dict[str, Any], *, rules: dict[str, Any],
                rule: dict[str, Any]) -> dict[str, Any]:
    """One arm against A on one model: gain, noise, added tokens and dollars, verdict inputs."""
    tasks = sorted(set(r["task_id"] for r in base["results"] if not r.get("skipped"))
                   & set(r["task_id"] for r in cand["results"] if not r.get("skipped")))
    bs, cs = stats(acceptance_rates(base["results"], tasks)), stats(acceptance_rates(cand["results"], tasks))
    cmp = compare(base, cand, rules, allow_cross_arm=True)
    out: dict[str, Any] = {"tasks": tasks, "acceptance": {"A": bs, "arm": cs},
                           "compare_verdict": cmp.get("verdict"),
                           "moved": cmp.get("moved"), "notes": cmp.get("notes") or []}
    if not bs["n"] or not cs["n"]:
        out.update(gain_pp=None, band_pp=None, beyond_noise=False, worth=False,
                   why="no complete pass on both arms")
        return out
    k = float(rules.get("k_stdev", 2.0))
    band = max(float(rule.get("abs_floor_pp", 0.0)), 100.0 / len(tasks),
               k * 100 * max(bs["stdev"], cs["stdev"]))
    gain = (cs["mean"] - bs["mean"]) * 100
    m = cmp.get("metrics") or {}
    n_tasks = max(len(tasks), 1)

    def per_build(metric):
        x = m.get(metric) or {}
        return (x.get("delta") or 0.0) / n_tasks if x else 0.0

    added_tokens, added_usd = per_build("tokens_in"), per_build("cost_usd")
    priced = any(float((r.get("metrics") or {}).get("cost_usd") or 0) > 0
                 for r in base["results"] + cand["results"])
    beyond = gain > band + 1e-9
    if not beyond:
        worth, why = False, (f"gain {gain:+.1f}pp is inside the noise ({band:.1f}pp)"
                             if gain > 0 else f"no gain ({gain:+.1f}pp, noise {band:.1f}pp)")
    elif (m.get("success_rate") or {}).get("verdict") == "worse":
        # The one quality veto. Cost is judged once, below; the suite's cost and time guards are
        # not applied a second time.
        worth, why = False, "the success rate got worse beyond noise"
    elif priced:
        limit = gain * float(rule.get("max_usd_per_pp", 0.10))
        worth = added_usd <= limit
        why = (f"+{gain:.1f}pp for ${added_usd:+.4f}/build (limit ${limit:.4f})")
    else:
        limit = gain * float(rule.get("max_tokens_per_pp", 20000))
        worth = added_tokens <= limit
        why = f"+{gain:.1f}pp for {added_tokens:+,.0f} input tokens/build (limit {limit:,.0f})"
    out.update(gain_pp=round(gain, 2), band_pp=round(band, 2), beyond_noise=beyond, worth=worth,
               added_tokens_per_build=round(added_tokens), added_usd_per_build=round(added_usd, 4),
               priced=priced, why=why, passes=min(bs["n"], cs["n"]),
               range_pp={"A": [round(bs["min"] * 100, 1), round(bs["max"] * 100, 1)],
                         "arm": [round(cs["min"] * 100, 1), round(cs["max"] * 100, 1)]},
               findings={"A": findings_totals(base["results"]),
                         "arm": findings_totals(cand["results"])},
               injection=injection_check(
                   base["results"], cand["results"],
                   exact=all(str((rep.get("run") or {}).get("engine") or "") == "scripted"
                             for rep in (base, cand))))
    return out


def _keep(arm: str, v: dict[str, Any]) -> str:
    if (v.get("passes") or 0) < MIN_KEEP_REPEAT:
        return f"provisional keep {arm} -> re-run at N>={MIN_KEEP_REPEAT}"
    return f"keep {arm}"


def _context(v: dict[str, Any]) -> str:
    if (v.get("passes") or 0) < MIN_KEEP_REPEAT:
        return f"provisional: use project context instead -> re-run at N>={MIN_KEEP_REPEAT}"
    return "use project context instead"


#: What the table says each arm does NOT measure.
NOT_COVERED = {
    "C": "skills and MCP tools are named in C's text, not granted (granting them would install "
         "the template's playbook on a shared role)",
    "S": "design-panel seats (T8): a code task holds no design meeting, so only build-agent "
         "staffing is measured",
}
def no_fit_note(report: dict[str, Any]) -> str:
    """'n of N tasks had no template fit' for an arm whose builds were A byte for byte on some
    tasks (not built, not counted), else ''."""
    results = report.get("results") or []
    every = {r["task_id"] for r in results}
    same = {r["task_id"] for r in results if r.get("same_as_baseline")}
    return f"{len(same)} of {len(every)} tasks had no template fit" if same else ""


def decide(reports: dict[tuple[str, str], dict[str, Any]], *, models: list[str],
           arms: list[str], rules: dict[str, Any], rule: dict[str, Any]
           ) -> list[dict[str, Any]]:
    """The decision table: one row per (place, model). `reports[(model, arm)]` is that cell's
    harness-bench report. Each context arm is judged against the template arm whose tokens it
    spends (DB against B, DC against C)."""
    rows = []
    for model in models:
        base = reports.get((model, BASELINE))
        if base is None:
            continue
        vs = {a: arm_vs_base(base, reports[(model, a)], rules=rules, rule=rule)
              for a in arms if a != BASELINE and (model, a) in reports}
        no_fit = {a: no_fit_note(reports[(model, a)]) for a in vs}
        run_arms = [a for a in ("B", "C", "DB", "DC") if a in vs]
        if run_arms:
            ctx_of = {t: c for c, t in CONTEXT_FOR.items()}
            keep = sorted((a for a in ("B", "C") if a in vs and vs[a]["worth"]),
                          key=lambda a: -(vs[a]["gain_pp"] or 0))
            decision = "drop"
            if keep:
                best = keep[0]
                d = vs.get(ctx_of[best])
                d_beats = bool(d and d["worth"] and (d["gain_pp"] or 0) - (vs[best]["gain_pp"] or 0)
                               > max(d["band_pp"] or 0, vs[best]["band_pp"] or 0))
                decision = _context(d) if d_beats else _keep(best, vs[best])
            else:
                ctx = sorted((a for a in CONTEXT_FOR if a in vs and vs[a]["worth"]),
                             key=lambda a: -(vs[a]["gain_pp"] or 0))
                if ctx:
                    decision = _context(vs[ctx[0]])
            rows.append({"place": RUN_TIME, "model": model, "decision": decision,
                         "arms": {a: vs[a] for a in run_arms},
                         "no_fit": {a: no_fit[a] for a in run_arms if no_fit[a]},
                         **({"not_covered": NOT_COVERED["C"]} if "C" in vs else {})})
        if "S" in vs:
            rows.append({"place": DESIGN_TIME, "model": model,
                         "decision": _keep("S", vs["S"]) if vs["S"]["worth"] else "drop",
                         "arms": {"S": vs["S"]}, "not_covered": NOT_COVERED["S"],
                         "no_fit": {"S": no_fit["S"]} if no_fit["S"] else {}})
    return rows


def render_decisions(rows: list[dict[str, Any]]) -> str:
    lines = [f"{'place':<12} {'model':<10} {'arm':<4} {'pass A':>11} {'pass arm':>11} "
             f"{'gain':>8} {'noise':>7} {'+tok/build':>11} {'+$/build':>9}  {'findings ~t/f':<13} "
             "decision / why"]
    for row in rows:
        first = True
        for arm, v in row["arms"].items():
            ra, rb = (v.get("range_pp") or {}).get("A"), (v.get("range_pp") or {}).get("arm")
            f = (v.get("findings") or {}).get("arm") or {}
            tf = ("-" if f.get("true") is None else f"{f['true']}/{f['false']}") + f" of {f.get('findings', 0)}"
            label = row["decision"] if first else ""
            lines.append(
                f"{row['place'] if first else '':<12} {row['model'] if first else '':<10} {arm:<4} "
                f"{(f'{ra[0]:.0f}-{ra[1]:.0f}%' if ra else '-'):>11} "
                f"{(f'{rb[0]:.0f}-{rb[1]:.0f}%' if rb else '-'):>11} "
                f"{(format(v['gain_pp'], '+.1f') + 'pp') if v.get('gain_pp') is not None else '-':>8} "
                f"{(format(v['band_pp'], '.1f') + 'pp') if v.get('band_pp') is not None else '-':>7} "
                f"{v.get('added_tokens_per_build', 0):>+11,} "
                f"{v.get('added_usd_per_build', 0):>+9.4f}  {tf:<13} "
                f"{(label.upper() + ': ') if label else ''}{v.get('why', '')}")
            first = False
    lines.append("~t/f: true/false review findings against the task's key, approximate (a key "
                 "entry is matched by words, not proven present in that build's diff)")
    for row in rows:
        for arm, note in (row.get("no_fit") or {}).items():
            lines.append(f"no fit ({row['model']} {arm}): {note} (the judged pick was the plain "
                         "agent: those builds are A's, not run, not counted)")
    for row in rows:
        if row.get("not_covered"):
            lines.append(f"not covered ({row['model']}): {row['not_covered']}")
    seen = set()
    for row in rows:
        for arm, v in row["arms"].items():
            inj = v.get("injection") or {}
            if "text_free" in inj:
                lines.append(f"{row['model']} {arm} sends A's prompts: "
                             + ("not checked (a real engine's token counts are not exact)"
                                if inj["text_free"] is None
                                else "yes, every stage identical in size" if inj["text_free"]
                                else f"NO, differs at {', '.join(inj['leaked'])}"))
            if not inj.get("block_tokens") or (row["model"], arm) in seen:
                continue
            seen.add((row["model"], arm))
            carried = ", ".join(f"{s} {d['carried']:g}/{d['calls']:g}"
                                for s, d in (inj.get("stages") or {}).items())
            lines.append(f"text reached ({row['model']} {arm}, {inj['block_tokens']} tokens; "
                         f"calls carrying it / calls per stage): {carried}"
                         + (f"; in the resumed session: {', '.join(inj['resumed'])}"
                            if inj.get("resumed") else "")
                         + (f"; MISSED {', '.join(inj['missed'])}" if inj.get("missed") else ""))
    return "\n".join(lines)


def render_text_tokens(plans: dict[tuple[str, str], dict[str, Any]], tasks: list[str],
                       arms: Iterable[str]) -> str:
    """The text each arm actually sent per task, in tokens; a context arm shows its budget too
    (a small fixture can run out of project before the budget does)."""
    shown = [a for a in arms if a != BASELINE]
    lines = ["text tokens per arm and task (context arms: sent of budget):",
             f"  {'task':<22}" + "".join(f"{a:>15}" for a in shown)]
    for t in tasks:
        cells = []
        for a in shown:
            p = plans.get((t, a)) or {}
            cell = str(p.get("block_tokens", "-"))
            if p.get("budget_tokens"):
                cell += f" of {p['budget_tokens']}"
            cells.append(f"{cell:>15}")
        lines.append(f"  {t:<22}" + "".join(cells))
    return "\n".join(lines)


def render_staffing(crews: dict[str, dict[str, Any]]) -> str:
    """Per task, per seat: the shortlist, the pick, and why (the judgment's own reason), and
    whether it is the plain role agent's fallback (`weak`)."""
    lines = ["staffing per task (T4's pick: word shortlist, then one model judgment):"]
    for task, crew in crews.items():
        j = crew.get("judgment") or {}
        state = ("UNAVAILABLE: " + (j.get("status") or "none") + (f" ({j['reason']})"
                                                                   if j.get("reason") else "")
                 if not crew.get("available")
                 else "scripted stand-in, not a judgment" if j.get("stand_in")
                 else "judged" + (" (kept from an earlier ask)" if j.get("cached") else ""))
        by = j.get("by") or {}
        if by:
            state += " by " + ", ".join(f"{k} {v}" for k, v in sorted(by.items()))
        lines.append(f"  {task}: {state}")
        for seat in ("build", "review"):
            s = crew.get(f"{seat}_seat") or {}
            pick = s.get("pick") or f"plain ({s.get('plain')})"
            lines.append(f"    {seat}: {' > '.join(s.get('shortlist') or []) or '-'}")
            lines.append(f"      pick {pick}{' [weak]' if s.get('weak') else ''}"
                         + (f", suggested {s['suggested']}" if s.get("suggested") else "")
                         + f": {s.get('why') or '-'}")
    return "\n".join(lines)


def arms_note(arms: Iterable[str]) -> str:
    return "\n".join(f"  {a}  {ARM_INFO[a]['place'] or 'baseline':<12} {ARM_INFO[a]['label']}"
                     for a in arms)


def first_run_repeat(n_tasks: int) -> dict[str, Any]:
    """Why N: with n tasks a pass's pass rate moves in steps of 100/n points; N passes give the
    stdev compare.py's band needs (N >= 2), and N = 3 is the smallest N whose stdev is not a
    two-point coin. What it can see: a gain of at least one task per pass, every pass."""
    return {"repeat": 3, "step_pp": round(100 / max(n_tasks, 1), 1),
            "min_detectable_pp": round(100 / max(n_tasks, 1), 1) if n_tasks else None,
            "why": "N=3 is the smallest repeat with a real spread; on 3 tasks one task's flip is "
                   f"{100 / max(n_tasks, 1):.0f}pp and never counts as a gain, so this run screens "
                   "for large effects only; any gain it finds is a provisional keep, re-run at "
                   f"N>={MIN_KEEP_REPEAT} before it is kept"}
