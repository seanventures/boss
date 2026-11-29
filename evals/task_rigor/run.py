"""BOSS decision eval harness (BOSSAPP-580 / JEV-0b).

Scores the production keyword rules deterministically offline and supports pluggable
Jev / Jev+Claude / Claude evaluators behind BOSS's typed_decisions adapter boundary.

In default offline CI mode (`--mode keyword`, or without `--live`), only `keyword` is
executed and model rows stay `"not measured"` — numbers are never fabricated.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = Path(__file__).resolve().parent
if str(ROOT / "engine") not in sys.path:
    sys.path.insert(0, str(ROOT / "engine"))


def _load_adapters():
    spec = importlib.util.spec_from_file_location("task_rigor_adapters", EVAL_DIR / "adapters.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("evals/task_rigor/adapters.py could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_adapters = _load_adapters()

CANONICAL_FAMILIES = _adapters.CANONICAL_FAMILIES
FAMILY_ALIASES = _adapters.FAMILY_ALIASES
FAMILY_TO_ALIAS = _adapters.FAMILY_TO_ALIAS
METHOD_KEYS = _adapters.METHOD_KEYS
METHOD_DISPLAY_NAMES = _adapters.METHOD_DISPLAY_NAMES
DEFAULT_FALLBACK_BELOW = _adapters.DEFAULT_FALLBACK_BELOW

CasePrediction = _adapters.CasePrediction
DecisionEvaluator = _adapters.DecisionEvaluator
DeciderEvaluator = _adapters.DeciderEvaluator
KeywordEvaluator = _adapters.KeywordEvaluator
RowScore = _adapters.RowScore
build_injected_evaluators = _adapters.build_injected_evaluators
build_live_evaluators = _adapters.build_live_evaluators
question_for_case = _adapters.question_for_case
resolve_family = _adapters.resolve_family
resolve_method = _adapters.resolve_method

COLUMNS = ("accuracy", "false_negatives", "p95_latency_ms", "cost_per_call")
EXTENDED_COLUMNS = ("accuracy", "false_negatives", "p95_latency_ms", "override_rate", "cost_per_call")
NOT_MEASURED = "not measured"
MODEL_ROWS = ("jev", "jev+claude", "claude")


def _spec(row: dict) -> dict:
    return _adapters.task_spec(row)


def _open_profile() -> dict:
    return _adapters.open_profile()


def _timed(fn):
    start = time.perf_counter()
    value = fn()
    return value, (time.perf_counter() - start) * 1000.0


def _p95(samples: list[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = math.ceil(0.95 * len(ordered)) - 1
    return ordered[min(max(rank, 0), len(ordered) - 1)]


def _is_cautious_false_negative(canonical_family: str, row: Mapping[str, Any], predicted: Any) -> bool:
    """True when the classifier missed the cautious / safety-critical class."""
    if canonical_family == "sensitivity":
        return bool(row["label"]) and predicted is not True
    if canonical_family == "rigor":
        label = int(row["label"])
        return label == 3 and (not isinstance(predicted, int) or isinstance(predicted, bool) or predicted < 3)
    if canonical_family == "look":
        return row["label"] == "look" and predicted != "look"
    if canonical_family == "verdict":
        label = row["label"]
        return label in ("revise", "refuted") and predicted != label
    return False


def _is_correct(canonical_family: str, row: Mapping[str, Any], predicted: Any) -> bool:
    if canonical_family == "sensitivity":
        return isinstance(predicted, bool) and predicted == bool(row["label"])
    if canonical_family == "rigor":
        return isinstance(predicted, int) and not isinstance(predicted, bool) and predicted == int(row["label"])
    if canonical_family in ("look", "verdict"):
        return predicted == row["label"]
    return False


def _score_row(
    canonical_family: str,
    rows: Sequence[Mapping[str, Any]],
    method: str,
    evaluator: Optional[DecisionEvaluator],
) -> RowScore:
    display_name = METHOD_DISPLAY_NAMES[method]
    total = len(rows)
    if evaluator is None:
        return RowScore(method=method, display_name=display_name, measured=False, total=total)
    correct = 0
    false_negatives = 0
    escalated_count = 0
    overridden_count = 0
    latencies: list[float] = []
    costs: list[float] = []
    all_costs_known = True

    for row in rows:
        pred = evaluator.predict(canonical_family, row)
        latencies.append(float(pred.latency_ms))
        if _is_correct(canonical_family, row, pred.value):
            correct += 1
        if _is_cautious_false_negative(canonical_family, row, pred.value):
            false_negatives += 1
        if pred.escalated:
            escalated_count += 1
        if pred.overridden:
            overridden_count += 1
        if pred.cost_usd is None:
            all_costs_known = False
        else:
            costs.append(float(pred.cost_usd))

    accuracy = (correct / total) if total else 0.0
    override_rate = (overridden_count / total) if total else 0.0
    cost_per_call = (sum(costs) / total) if (all_costs_known and total) else (0.0 if all_costs_known else None)
    return RowScore(
        method=method,
        display_name=display_name,
        measured=True,
        total=total,
        correct=correct,
        false_negatives=false_negatives,
        accuracy=accuracy,
        p95_latency_ms=_p95(latencies),
        override_rate=override_rate,
        cost_per_call=cost_per_call,
        escalated_count=escalated_count,
        overridden_count=overridden_count,
    )


def evaluate_family(
    family: str,
    rows: Sequence[Mapping[str, Any]],
    evaluators: Optional[Mapping[str, Optional[DecisionEvaluator]]] = None,
) -> dict[str, RowScore]:
    """Evaluate one corpus family across all four rows (`keyword`, `jev`, `jev_plus_claude`, `claude`)."""
    canonical = resolve_family(family)
    active: dict[str, Optional[DecisionEvaluator]] = {
        "keyword": KeywordEvaluator(),
        "jev": None,
        "jev_plus_claude": None,
        "claude": None,
    }
    if evaluators is not None:
        active = {k: None for k in METHOD_KEYS}
        for key, ev in evaluators.items():
            active[resolve_method(key)] = ev
    return {
        method: _score_row(canonical, rows, method, active.get(method))
        for method in METHOD_KEYS
    }


def evaluate_corpus(
    corpus: Mapping[str, Sequence[Mapping[str, Any]]],
    evaluators: Optional[Mapping[str, Optional[DecisionEvaluator]]] = None,
    *,
    families: Optional[Sequence[str]] = None,
) -> dict[str, dict[str, RowScore]]:
    """Evaluate selected (or all) corpus families across the four pluggable evaluator rows."""
    selected = [resolve_family(f) for f in families] if families else list(CANONICAL_FAMILIES)
    return {
        family: evaluate_family(family, corpus[family], evaluators)
        for family in selected
    }


def _format_cost(method: str, value: Optional[float]) -> str:
    if value is None:
        return NOT_MEASURED
    if method == "keyword" and value == 0.0:
        return "0"
    return f"{value:.6f}"


def _format_row(score: RowScore, *, include_override_rate: bool) -> str:
    cols = EXTENDED_COLUMNS if include_override_rate else COLUMNS
    if not score.measured:
        return f"{score.display_name} | " + " | ".join(NOT_MEASURED for _ in cols)
    cells = [
        f"{float(score.accuracy or 0.0):.6f}",
        str(int(score.false_negatives or 0)),
        f"{float(score.p95_latency_ms or 0.0):.6f}",
    ]
    if include_override_rate:
        cells.append(f"{float(score.override_rate or 0.0):.6f}")
    cells.append(_format_cost(score.method, score.cost_per_call))
    return f"{score.display_name} | " + " | ".join(cells)


def format_table(
    results: Mapping[str, Mapping[str, RowScore]],
    *,
    include_override_rate: bool = False,
) -> str:
    cols = EXTENDED_COLUMNS if include_override_rate else COLUMNS
    sections: list[str] = []
    for family, rows in results.items():
        lines = [
            f"family {family}",
            "method | " + " | ".join(cols),
        ]
        for method in METHOD_KEYS:
            lines.append(_format_row(rows[method], include_override_rate=include_override_rate))
        sections.append("\n".join(lines))
    return "\n".join(sections)


def format_json_report(
    results: Mapping[str, Mapping[str, RowScore]],
    *,
    mode: str = "keyword",
    live: bool = False,
    failures: Optional[list[str]] = None,
) -> dict[str, Any]:
    families_out: dict[str, Any] = {}
    for family, rows in results.items():
        entry: dict[str, Any] = {
            "family": family,
            "methods": {method: rows[method].to_dict() for method in METHOD_KEYS},
        }
        if family in FAMILY_TO_ALIAS:
            entry["alias"] = FAMILY_TO_ALIAS[family]
        families_out[family] = entry
    report: dict[str, Any] = {
        "mode": mode,
        "live": live,
        "columns": list(EXTENDED_COLUMNS),
        "methods": list(METHOD_KEYS),
        "families": families_out,
    }
    if failures is not None:
        report["thresholds_ok"] = not failures
        report["threshold_failures"] = list(failures)
    return report


def check(scores: Mapping[str, Any], thresholds: dict) -> list[str]:
    """Every family below its floor in thresholds.json, as sentences. Empty: all at or above."""
    failures: list[str] = []
    for family, floor in thresholds["families"].items():
        if family not in scores:
            failures.append(f"{family}: not scored")
            continue
        item = scores[family]
        if isinstance(item, Mapping) and "keyword" in item:
            row = item["keyword"]
            if not isinstance(row, RowScore) or not row.measured:
                failures.append(f"{family}: keyword not measured")
                continue
            correct, false_negatives, total, _ = row.to_tuple()
        elif isinstance(item, RowScore):
            if not item.measured:
                failures.append(f"{family}: not measured")
                continue
            correct, false_negatives, total, _ = item.to_tuple()
        else:
            correct, false_negatives, total, _ = item
        accuracy = correct / total
        if accuracy + 1e-9 < float(floor["min_accuracy"]):
            failures.append(
                f"{family}: accuracy {accuracy:.6f} is below the floor "
                f"{float(floor['min_accuracy']):.6f}"
            )
        if false_negatives > int(floor["max_false_negatives"]):
            failures.append(
                f"{family}: {false_negatives} false negatives, the most allowed is "
                f"{int(floor['max_false_negatives'])}"
            )
    return failures


def _requested_methods(mode: str) -> tuple[str, ...]:
    cleaned = str(mode or "keyword").strip().lower()
    if cleaned == "all":
        return METHOD_KEYS
    if cleaned == "keyword":
        return ("keyword",)
    canonical = resolve_method(cleaned)
    return ("keyword", canonical)


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the BOSS decision eval (keyword baseline + pluggable Jev / Claude rows)."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify keyword scores against thresholds.json and exit non-zero on regression.",
    )
    parser.add_argument(
        "--mode",
        default="keyword",
        choices=("keyword", "jev", "jev_plus_claude", "jev+claude", "claude", "all"),
        help="Which evaluator rows to request (default: keyword, offline CI mode).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable live configured BOSS Jev/Claude adapters for non-keyword rows.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON including override_rate and cost_per_call.",
    )
    parser.add_argument(
        "--extended",
        action="store_true",
        help="Include override_rate column in the text table output.",
    )
    parser.add_argument(
        "--family",
        action="append",
        dest="families",
        help="Filter to specific family (repeatable; accepts look_vs_act as alias for look).",
    )
    parser.add_argument(
        "--fallback-below",
        type=float,
        default=None,
        help="Confidence threshold below which Jev escalates to Claude in jev+claude.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    corpus = json.loads((EVAL_DIR / "corpus.json").read_text())
    requested = _requested_methods(args.mode)

    if args.live and any(m != "keyword" for m in requested):
        evaluators = build_live_evaluators(
            methods=requested,
            fallback_below=args.fallback_below,
        )
    else:
        evaluators = {
            "keyword": KeywordEvaluator(),
            "jev": None,
            "jev_plus_claude": None,
            "claude": None,
        }

    results = evaluate_corpus(corpus, evaluators, families=args.families)

    failures: Optional[list[str]] = None
    if args.check:
        thresholds = json.loads((EVAL_DIR / "thresholds.json").read_text())
        keyword_scores = {
            family: rows["keyword"].to_tuple()
            for family, rows in results.items()
            if rows["keyword"].measured
        }
        failures = check(keyword_scores, thresholds)

    if args.as_json:
        print(json.dumps(format_json_report(results, mode=args.mode, live=args.live, failures=failures), indent=2))
    else:
        any_model_measured = any(
            rows[m].measured
            for rows in results.values()
            for m in ("jev", "jev_plus_claude", "claude")
        )
        print(format_table(results, include_override_rate=bool(args.extended or any_model_measured)))

    if failures is None:
        return 0
    for line in failures:
        print(f"BELOW THE FLOOR: {line}", file=sys.stderr)
    if not failures:
        print(
            "decision eval: every family at or above its floor (thresholds.json)",
            file=sys.stderr,
        )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
