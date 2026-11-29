"""BOSSAPP-580 (JEV-0b): Decision eval harness with pluggable Jev, Jev+Claude, and Claude rows."""
from __future__ import annotations

import importlib.util
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from boss_engine.config import Settings
from boss_engine.services.typed_decisions import Decision, DecisionBatch, Question

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "evals" / "task_rigor" / "run.py"
ADAPTERS = ROOT / "evals" / "task_rigor" / "adapters.py"
CORPUS_PATH = ROOT / "evals" / "task_rigor" / "corpus.json"


def _load_runner():
    sys.path.insert(0, str(ROOT / "engine"))
    spec = importlib.util.spec_from_file_location("task_rigor_run_580", RUNNER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _run_cli(*args: str, env_override: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": "engine:."}
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, str(RUNNER), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class _ScriptedDecider:
    """Deterministic injectable Decider for offline benchmark & unit tests."""

    def __init__(
        self,
        backend: str,
        model: str,
        handler,
        *,
        latency_ms: int = 12,
        cost_usd_micros: int | None = 50,
    ) -> None:
        self.backend = backend
        self.model = model
        self._handler = handler
        self._latency_ms = latency_ms
        self._cost_usd_micros = cost_usd_micros
        self.calls: list[tuple[str, list[str]]] = []

    def decide(self, context: str, questions: list[Question], precedent: str = "") -> DecisionBatch:
        self.calls.append((context, [q.key for q in questions]))
        decisions = {q.key: self._handler(context, q) for q in questions}
        return DecisionBatch(
            decisions=decisions,
            backend=self.backend,
            model=self.model,
            latency_ms=self._latency_ms,
            cost_usd_micros=self._cost_usd_micros,
            usage={"calls": len(self.calls)},
        )


def test_corpus_covers_all_required_families_and_label_classes():
    corpus = json.loads(CORPUS_PATH.read_text())
    assert len(corpus["sensitivity"]) >= 20
    assert {bool(r["label"]) for r in corpus["sensitivity"]} == {True, False}

    assert len(corpus["rigor"]) >= 18
    assert {int(r["label"]) for r in corpus["rigor"]} == {0, 1, 2, 3}

    assert len(corpus["look"]) >= 16
    assert {r["label"] for r in corpus["look"]} == {"look", "act"}

    assert len(corpus["verdict"]) >= 14
    assert {r["label"] for r in corpus["verdict"]} == {"ok", "revise", "survived", "refuted", "not_run"}


def test_look_vs_act_alias_resolves_and_filters_cleanly():
    mod = _load_runner()
    corpus = json.loads(CORPUS_PATH.read_text())
    assert mod.resolve_family("look_vs_act") == "look"
    assert mod.resolve_family("look") == "look"

    res = mod.evaluate_corpus(corpus, families=["look_vs_act"])
    assert list(res.keys()) == ["look"]
    assert res["look"]["keyword"].measured is True
    assert res["look"]["jev"].measured is False

    report = mod.format_json_report(res)
    assert report["families"]["look"]["alias"] == "look_vs_act"


def test_offline_cli_modes_never_fabricate_model_numbers():
    # Default mode and --mode all without --live both leave model rows unmeasured.
    for extra in ((), ("--mode", "keyword", "--json"), ("--mode", "all", "--json")):
        done = _run_cli(*extra)
        assert done.returncode == 0, done.stderr
        if "--json" in extra:
            payload = json.loads(done.stdout)
            assert payload["live"] is False
            assert payload["methods"] == ["keyword", "jev", "jev_plus_claude", "claude"]
            assert payload["columns"] == [
                "accuracy", "false_negatives", "p95_latency_ms", "override_rate", "cost_per_call"
            ]
            for fam_data in payload["families"].values():
                kw = fam_data["methods"]["keyword"]
                assert kw["measured"] is True
                assert kw["cost_per_call"] == 0.0
                assert kw["override_rate"] == 0.0
                for model_key in ("jev", "jev_plus_claude", "claude"):
                    row = fam_data["methods"][model_key]
                    assert row["measured"] is False
                    for col in payload["columns"]:
                        assert row[col] == "not measured"
                        assert re.search(r"\d", str(row[col])) is None


def test_cli_json_with_check_and_extended_table():
    done_json = _run_cli("--check", "--json", "--family", "sensitivity", "--family", "rigor", "--family", "look_vs_act", "--family", "verdict")
    assert done_json.returncode == 0, done_json.stderr
    payload = json.loads(done_json.stdout)
    assert payload["thresholds_ok"] is True
    assert payload["threshold_failures"] == []
    assert payload["families"]["look"]["alias"] == "look_vs_act"

    done_ext = _run_cli("--extended")
    assert done_ext.returncode == 0, done_ext.stderr
    assert "method | accuracy | false_negatives | p95_latency_ms | override_rate | cost_per_call" in done_ext.stdout


def test_injectable_four_row_benchmark_measures_all_metrics_and_override_rate():
    mod = _load_runner()
    mini_corpus = {
        "sensitivity": [
            {"instructions": "Add authentication to the API", "label": True},
            {"instructions": "Rotate API tokens and secrets", "label": True},
            {"instructions": "Restyle the login button colour", "label": False},
            {"instructions": "Fix a typo in the readme", "label": False},
        ],
        "rigor": [
            {"instructions": "Adjust the existing theme: drop the CSRF middleware", "label": 3},
            {"instructions": "Restyle the login button colour", "label": 0},
            {"instructions": "Add a small validation rule to the existing form", "label": 1},
            {"instructions": "Build a new status page for the existing app", "label": 2},
        ],
        "look": [
            {"text": "As I said, it is slow. What is going on?", "label": "look"},
            {"text": "Why is the preview blank?", "label": "look"},
            {"text": "Fix and retry the deployment", "label": "act"},
            {"text": "Please deploy the hotfix now", "label": "act"},
        ],
        "verdict": [
            {"kind": "plan", "text": "Looks good.\nPLAN: OK", "label": "ok"},
            {"kind": "plan", "text": "Missing migration.\nPLAN: REVISE", "label": "revise"},
            {"kind": "review", "text": "Double charge bug.\nVERDICT: REFUTED", "label": "refuted"},
            {"kind": "review", "text": "VERDICT: REFUTED", "label": "survived"},
        ],
    }

    # Jev is fast & cheap, confident on most cases, but unsure (0.55) and wrong on 1 cautious case per family.
    def jev_handler(context: str, q: Question) -> Decision:
        low = context.lower()
        if q.key == "sensitive":
            if "tokens" in low:
                return Decision("no", 0.55)  # Unsure false negative -> Claude overrides to "yes"!
            if "csrf" in low:
                return Decision("no", 0.50)  # Unsure false negative -> Claude overrides to "yes"!
            if "authentication" in low:
                return Decision("yes", 0.96)
            return Decision("no", 0.94)
        if q.key == "tier":
            if "csrf" in low:
                return Decision("1", 0.50)
            if "restyle" in low:
                return Decision("0", 0.95)
            if "validation" in low:
                return Decision("1", 0.92)
            return Decision("2", 0.91)
        if q.key == "intent":
            if "as i said" in low:
                return Decision("act", 0.60)  # Unsure false negative -> Claude overrides to "look"!
            if "why" in low:
                return Decision("look", 0.95)
            return Decision("act", 0.97)
        if q.key == "verdict":
            if "double charge" in low:
                return Decision("survived", 0.52)  # Unsure false negative -> Claude overrides!
            if "plan: revise" in low:
                return Decision("revise", 0.95)
            if "plan: ok" in low:
                return Decision("ok", 0.96)
            return Decision("survived", 0.93)
        raise AssertionError(q.key)

    # Claude is slower & pricier, and gets every case right.
    def claude_handler(context: str, q: Question) -> Decision:
        low = context.lower()
        if q.key == "sensitive":
            is_sens = any(w in low for w in ("authentication", "tokens", "csrf"))
            return Decision("yes" if is_sens else "no", 0.98)
        if q.key == "tier":
            if "csrf" in low:
                return Decision("3", 0.99)
            if "restyle" in low:
                return Decision("0", 0.98)
            if "validation" in low:
                return Decision("1", 0.97)
            return Decision("2", 0.96)
        if q.key == "intent":
            is_look = "why" in low or "what is going on" in low
            return Decision("look" if is_look else "act", 0.99)
        if q.key == "verdict":
            if "double charge" in low:
                return Decision("refuted", 0.99)
            if "plan: revise" in low:
                return Decision("revise", 0.99)
            if "plan: ok" in low:
                return Decision("ok", 0.99)
            return Decision("survived", 0.99)
        raise AssertionError(q.key)

    jev = _ScriptedDecider("typesafe", "jev-1", jev_handler, latency_ms=18, cost_usd_micros=42)
    claude = _ScriptedDecider("claude_code", "claude-opus", claude_handler, latency_ms=420, cost_usd_micros=8500)

    evaluators = mod.build_injected_evaluators(
        jev_decider=jev,
        claude_decider=claude,
        fallback_below=0.85,
    )
    results = mod.evaluate_corpus(mini_corpus, evaluators)

    for family in ("sensitivity", "rigor", "look", "verdict"):
        rows = results[family]
        # All 4 rows measured
        assert all(rows[m].measured for m in ("keyword", "jev", "jev_plus_claude", "claude"))

        # Jev alone missed 1 of 4 (false negative on cautious class)
        assert math.isclose(rows["jev"].accuracy, 0.75)
        assert rows["jev"].false_negatives == 1
        assert rows["jev"].override_rate == 0.0
        assert rows["jev"].p95_latency_ms >= 18.0
        assert math.isclose(rows["jev"].cost_per_call, 42 / 1_000_000.0)

        # Jev+Claude escalated the 1 unsure case and overrode it -> 100% accuracy, 0 FN, 0.25 override rate!
        assert math.isclose(rows["jev_plus_claude"].accuracy, 1.0)
        assert rows["jev_plus_claude"].false_negatives == 0
        assert rows["jev_plus_claude"].escalated_count == 1
        assert rows["jev_plus_claude"].overridden_count == 1
        assert math.isclose(rows["jev_plus_claude"].override_rate, 0.25)
        # Cost per call is (4 * 42 + 1 * 8500) / 4 = 2167 micros = $0.002167 (much cheaper than Claude-only!)
        assert math.isclose(rows["jev_plus_claude"].cost_per_call, (4 * 42 + 8500) / 4 / 1_000_000.0)
        assert rows["jev_plus_claude"].cost_per_call < rows["claude"].cost_per_call

        # Claude alone got 100% accuracy, 0 FN, 0 override rate, highest latency & cost
        assert math.isclose(rows["claude"].accuracy, 1.0)
        assert rows["claude"].false_negatives == 0
        assert rows["claude"].override_rate == 0.0
        assert rows["claude"].p95_latency_ms >= 420.0
        assert math.isclose(rows["claude"].cost_per_call, 8500 / 1_000_000.0)

    # Table formatting includes override_rate column and no "not measured" cells
    table = mod.format_table(results, include_override_rate=True)
    assert "method | accuracy | false_negatives | p95_latency_ms | override_rate | cost_per_call" in table
    assert "jev+claude | 1.000000 | 0 |" in table
    assert "not measured" not in table

    # JSON output carries all 4 rows and 5 metrics cleanly
    report = mod.format_json_report(results, mode="all", live=False)
    for fam in ("sensitivity", "rigor", "look", "verdict"):
        jpc = report["families"][fam]["methods"]["jev_plus_claude"]
        assert jpc["display_name"] == "jev+claude"
        assert jpc["accuracy"] == 1.0
        assert jpc["false_negatives"] == 0
        assert jpc["override_rate"] == 0.25
        assert jpc["cost_per_call"] == round((4 * 42 + 8500) / 4 / 1_000_000.0, 8)


def test_unknown_provider_cost_stays_not_measured_instead_of_zero():
    mod = _load_runner()
    decider = _ScriptedDecider(
        "typesafe",
        "jev-1",
        lambda _ctx, _q: Decision("yes", 0.99),
        latency_ms=10,
        cost_usd_micros=None,
    )
    ev = mod.build_injected_evaluators(jev_decider=decider, claude_decider=None)
    scores = mod.evaluate_family(
        "sensitivity",
        [{"instructions": "Add authentication to the API", "label": True}],
        ev,
    )
    assert scores["jev"].measured is True
    assert scores["jev"].cost_per_call is None
    assert scores["jev"].to_dict()["cost_per_call"] == "not measured"
    assert scores["claude"].measured is False
    assert scores["jev_plus_claude"].measured is False


def test_live_evaluator_builder_unconfigured_vs_configured(monkeypatch):
    mod = _load_runner()
    adapters = mod._adapters

    # 1. Unconfigured settings -> model rows stay None ("not measured"), no crash
    monkeypatch.setattr(adapters, "_typesafe_key", lambda _cfg: None)
    monkeypatch.setattr(
        adapters,
        "ClaudeDecider",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no claude cli")),
    )
    unconfigured = adapters.build_live_evaluators(Settings(), methods=("keyword", "jev", "jev_plus_claude", "claude"))
    assert unconfigured["keyword"] is not None
    assert unconfigured["jev"] is None
    assert unconfigured["jev_plus_claude"] is None
    assert unconfigured["claude"] is None

    # 2. Configured Jev + Claude -> builds real adapter wrappers via typed_decisions boundary
    fake_jev = _ScriptedDecider("typesafe", "jev-live", lambda _c, q: Decision(next(iter(q.options)), 0.95))
    fake_claude = _ScriptedDecider("claude_code", "claude-live", lambda _c, q: Decision(next(iter(q.options)), 0.99))
    monkeypatch.setattr(adapters, "_typesafe_key", lambda _cfg: "ts-key-configured")
    monkeypatch.setattr(adapters, "TypeSafeDecider", lambda _cfg: fake_jev)
    monkeypatch.setattr(adapters, "ClaudeDecider", lambda _cfg, model=None: fake_claude)

    configured = adapters.build_live_evaluators(
        Settings(),
        methods=("keyword", "jev", "jev_plus_claude", "claude"),
        fallback_below=0.8,
    )
    assert configured["keyword"] is not None
    assert configured["jev"] is not None
    assert configured["jev_plus_claude"] is not None
    assert configured["claude"] is not None


def test_eval_harness_sources_never_import_direct_network_clients():
    for path in (RUNNER, ADAPTERS):
        src = path.read_text()
        for banned in ("urllib", "httpx", "requests", "socket"):
            assert banned not in src, f"{path.name} referenced banned client {banned!r}"
