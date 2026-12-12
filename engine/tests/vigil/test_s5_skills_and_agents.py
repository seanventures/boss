"""Operation Vigil S5, no database: the health_model skill kind (parse, normalise, validate, no
secrets, live plausibility with a fake source, the model the pipeline reads), the agents' answer
parsing and their scripted conformance replies, the validator's adjudication contract, the
root-cause card, and feedback's tuning and learning text."""
from __future__ import annotations

import json

import numpy as np
import pytest

from boss_engine.vigil import agents, feedback, rootcause, scripted
from boss_engine.vigil import skills as hs
from boss_engine.vigil import validator
from boss_engine.vigil.detect.windows import Finding
from boss_engine.vigil.series import Series, SeriesKey, SignalMeta
from boss_engine.vigil.settings import VigilSettings
from boss_engine.vigil.verify import Check, Verdict

# ── the skill kind ────────────────────────────────────────────────────────────────────────────


def test_the_demo_skill_is_valid_and_reads_as_a_model():
    doc = hs.normalise(hs.parse(hs.demo_skill_text()))
    assert hs.validate(doc) == []
    model = hs.to_model(doc, skill_key="health_demo_fleet", version=2)
    assert model["version"] == "2" and model["dependencies"]["checkout-api"] == [
        "payments-db", "auth-api"]
    from boss_engine.vigil.health import validate_skill

    assert validate_skill(model) == []
    body = hs.knowledge_of(doc)
    assert hs.is_health_model(body) and hs.parse(body)["name"] == "demo-fleet"
    assert hs.skill_key_for("Demo fleet!") == "health_demo_fleet"


def test_markdown_with_a_fence_parses_and_aliases_fold():
    text = ("---\nname: x\n---\n# Health\n\n```yaml\nkind: health_model\nname: edge\n"
            "dependencies: {edge: [db]}\nversion: 9\n```\n")
    doc = hs.normalise(hs.parse(text))
    assert doc["depends_on"] == {"edge": ["db"]} and "version" not in doc
    assert doc["schema"] == hs.SCHEMA and doc["services"] == "*"


@pytest.mark.parametrize("hosts,needle", [
    ([{"name": "db", "host_id": "h1", "password": "hunter2"}], "credential"),
    ([{"name": "db", "ssh": "root@10.0.0.1"}], "only"),
    ([{"name": "db"}], "reach it through"),
    ([{"name": "db", "kubectl_context": "prod", "secret_ref": "plain-text"}], "vault reference"),
])
def test_hosts_are_references_only(hosts, needle):
    doc = hs.normalise({"name": "x", "investigate": {"hosts": hosts}})
    assert any(needle in p for p in hs.validate(doc)), hs.validate(doc)


def test_a_literal_token_anywhere_is_refused():
    doc = hs.normalise({"name": "x", "description": "use ghp_abcdefghijklmnopqrstuvwxyz0123456789",
                        "investigate": {"logs": [{"source": "ts_1", "api_key": "abc123"}]}})
    problems = hs.validate(doc)
    assert any("description" in p and "credential" in p for p in problems)
    assert any("api_key" in p for p in problems)
    ok = hs.normalise({"name": "x", "investigate": {"hosts": [
        {"name": "prod", "kubectl_context": "prod", "secret_ref": "sr_abc123"}]}})
    assert hs.validate(ok) == []


def test_schema_errors_are_named():
    bad = hs.normalise({"name": "x", "planes": {"a": "edge"}, "weights": {"speed": 1},
                        "maintenance": [{"start": "nope"}], "colour": "red",
                        "investigate": {"repos": [{"repo": "not a repo"}], "pets": []}})
    p = " | ".join(hs.validate(bad))
    for needle in ("planes", "weights.speed", "maintenance[0]", "unknown fields ['colour']",
                   "investigate.repos[0]", "pets"):
        assert needle in p, needle


def test_plausibility_flags_too_strict_and_too_loose_targets():
    avail = np.full(24 * 28, 0.998)
    assert hs.plausibility("availability", avail, 0.995)["plausible"]
    strict = hs.plausibility("availability", avail, 0.9999)
    assert not strict["plausible"] and "too strict" in strict["note"]
    loose = hs.plausibility("availability", avail, 0.5)
    assert not loose["plausible"] and "looser" in loose["note"]
    pct = hs.plausibility("availability", avail * 100, 0.995)
    assert pct["plausible"]                                  # a percentage is read as one
    lat = hs.plausibility("latency", np.full(100, 0.2), 0.5)
    assert lat["plausible"] and lat["met_share"] == 1.0
    assert not hs.plausibility("latency", np.array([]), 0.5)["returns_data"]


class _FakeSource:
    def __init__(self, by_query):
        self.by_query = by_query
        self.asked = []

    def query_range(self, sq, start, end, step, dims):
        q = getattr(sq, "query", sq)
        self.asked.append(q)
        vals = self.by_query.get(q)
        if vals is None:
            return []
        t = np.arange(start, end, step)
        return [Series(SeriesKey("x", "r1"), SignalMeta(), step, t,
                       np.full(len(t), vals, dtype=float))]


def test_validate_live_checks_every_sli_returns_data_and_targets_are_plausible():
    doc = hs.normalise({"name": "x", "slis": {
        "availability": {"signal": "avail", "query": "good/total"},
        "errors": {"signal": "err", "query": "bad/total"},
        "latency": {"signal": "p99", "query": "p99"}},
        "targets": {"availability": 0.995, "error_slo": 0.999, "latency": {"p99": 0.5}}})
    src = _FakeSource({"good/total": 0.998, "bad/total": 0.0005})
    got = hs.validate_live(None, None, "org", doc, source_id="vs_x", source=src, now=1_765_000_000)
    by = {c["sli"]: c for c in got["checks"]}
    assert by["availability"]["plausible"] and by["errors"]["plausible"]
    assert by["latency"]["returns_data"] is False and not got["ok"]
    assert got["window"]["weeks"] == 4


# ── agents: answers and the scripted conformance replies ──────────────────────────────────────

def test_answer_of_reads_the_last_json_object():
    text = 'thinking {"a": 1} more\n{"outcome": "completed", "verdict": "confirmed"}'
    assert agents.answer_of(text) == {"outcome": "completed", "verdict": "confirmed"}
    assert agents.answer_of("no json here") == {}


def _prompt(kind, **facts):
    lines = "\n".join(f"  vigil_{k}: {json.dumps(v)}" for k, v in facts.items())
    return f"WHAT I WANT DONE\n{agents.MARK} {kind}. ...\n\nWHAT EARLIER STEPS PRODUCED\n{lines}"


def test_the_scripted_validator_weighs_the_checks():
    agree = [{"check": "requery", "result": "agree"}, {"check": "baseline", "result": "agree"},
             {"check": "changepoint", "result": "disagree"}]
    got = agents.answer_of(scripted.reply(_prompt("VALIDATOR", checks=agree)))
    assert got["verdict"] == "confirmed"
    maint = agree + [{"check": "changes", "result": "disagree", "detail": "inside maintenance"}]
    assert agents.answer_of(scripted.reply(_prompt("VALIDATOR", checks=maint)))[
        "verdict"] == "rejected"
    split = [{"check": "requery", "result": "agree"}, {"check": "baseline", "result": "disagree"}]
    assert agents.answer_of(scripted.reply(_prompt("VALIDATOR", checks=split)))[
        "verdict"] == "inconclusive"


def test_the_scripted_root_cause_answers_cause_first_failure_impact():
    facts = {"problem": {"id": "p1", "title": "checkout 5xx", "services": ["checkout-api"],
                         "regions": ["eu-central-1"], "start": "t0",
                         "origin": {"signal": "5xx", "region": "eu-central-1"}},
             "changes": [{"kind": "deploy", "title": "checkout r42", "ref": "dep_1"}],
             "tickets": [{"key": "SUP-1", "title": "connection reset"}]}
    got = agents.answer_of(scripted.reply(_prompt("ROOT CAUSE", **facts)))
    assert got["cause"] == "deploy checkout r42" and got["confidence"] == 0.7
    assert "1 customer ticket" in got["impact"]
    assert {e["kind"] for e in got["evidence"]} == {"report", "change", "ticket"}


def test_the_scripted_skill_author_writes_a_valid_skill():
    facts = {"name": "edge", "services": ["nginx-edge"],
             "signals": [{"id": "avail", "kind": "availability"}, {"id": "p99", "kind": "latency"},
                         {"id": "err", "kind": "errors"}]}
    got = agents.answer_of(scripted.reply(_prompt("SKILL AUTHOR", **facts)))
    doc = hs.normalise(hs.parse(got["skill_yaml"]))
    assert hs.validate(doc) == [] and doc["slis"]["latency"]["signal"] == "p99"


# ── the validator's adjudication contract ─────────────────────────────────────────────────────

def _f(fid="f1"):
    return Finding(id=fid, key=SeriesKey("rps", "eu-west-1", "checkout"), kind="anomaly",
                   direction="down", start=1000, end=4600, peak_ts=1000, observed=1.0,
                   expected=2.0, band_lo=1.8, band_hi=2.2, z=-6, p_value=1e-5,
                   magnitude_rel=-0.5, duration_s=3600, detectors={"baseline_how": -6},
                   severity=60)


def test_adjudication_asks_the_agent_per_disagreement_and_records_its_cost(monkeypatch):
    asked = []

    def fake_step(connection, app_settings, project_id, **kw):
        asked.append(kw)
        return {"status": "ended", "run_id": "arun_1", "answer": agents.Answer(
            fields={"verdict": "confirmed", "reason": "real drop", "start": 1300, "end": 4600},
            outcome="completed", reason="", engine=kw["engine"], model=kw["model"],
            agent_run_id="arun_1", prompt_tokens=100, completion_tokens=20, cost_usd=0.002)}

    from boss_engine.vigil import jobs

    monkeypatch.setattr(jobs, "step", fake_step)
    scope = {"settings": VigilSettings.from_dict({"validator": {"engine": "codex",
                                                                "model": "gpt-5"}}).to_dict(),
             "vigil_run_id": "vr_1", "workflow_run_id": "wr_1",
             "health_model": {"skills": [{"skill_key": "health_demo", "name": "demo"}]}}
    open_ = [Verdict("f1", "inconclusive", [Check("requery", "agree"),
                                            Check("baseline", "disagree")])]
    got = validator.adjudicate(None, None, "proj", None, open_, [_f()], scope)
    assert got[0].verdict == "confirmed" and got[0].note == "real drop"
    assert got[0].adjudicated_by == "agent:vigil_validator (codex/gpt-5)"
    assert got[0].cost["tokens"] == 120 and got[0].bounds == {"start": 1300, "end": 4600}
    assert asked[0]["engine"] == "codex" and asked[0]["skills"] == ["health_demo"]
    assert asked[0]["role"] == "validator" and "VALIDATOR" in asked[0]["ask"]
    assert asked[0]["key"] == "vr_1:val:f1"            # idempotent per finding
    # While the agent's run is still going, the step WAITS (no lease held, no agent inline).
    from boss_engine.services.workflow_capability_runner import CapabilityWaitError

    monkeypatch.setattr(jobs, "step", lambda *a, **k: {"status": "pending", "run_id": "arun_1",
                                                       "answer": None})
    with pytest.raises(CapabilityWaitError, match="1 validator agent run"):
        validator.adjudicate(None, None, "proj", None, open_, [_f()], scope)


def test_an_agent_that_cannot_run_leaves_the_finding_inconclusive(monkeypatch):
    def broken(*a, **k):
        raise agents.AgentError("the budget refused the call")

    from boss_engine.vigil import jobs

    monkeypatch.setattr(jobs, "step", broken)
    scope = {"settings": VigilSettings().to_dict()}
    open_ = [Verdict("f1", "inconclusive", [])]
    got = validator.adjudicate(None, None, "p", None, open_, [_f()], scope)
    assert got[0].verdict == "inconclusive" and "budget refused" in got[0].note


# ── root cause ────────────────────────────────────────────────────────────────────────────────

def test_root_cause_selects_validated_critical_problems_capped():
    doc = {"problems": {"new": [
        {"id": "a", "severity": 95, "verdict": "confirmed", "region_tier": 0},
        {"id": "b", "severity": 85, "verdict": "inconclusive", "region_tier": 1},
        {"id": "c", "severity": 90, "verdict": "rejected", "region_tier": 0},
        {"id": "d", "severity": 50, "verdict": "confirmed", "region_tier": 0},
        {"id": "e", "severity": 99, "verdict": "confirmed", "region_tier": 0,
         "root_cause": {"cause": "x"}}], "ongoing": [], "recurring": []}}
    st = VigilSettings.from_dict({"root_cause": {"auto_severity": 80, "max_per_run": 2}})
    assert rootcause.select(doc, st) == ["a", "b"]


def test_the_card_is_cause_first_failure_impact_with_cost():
    ans = agents.Answer(fields={"cause": "bad config push", "first_failure": "5xx on checkout",
                                "impact": "2 regions", "confidence": 1.7,
                                "evidence": [{"kind": "change", "ref": "https://x", "title": "r"},
                                             "https://y"], "suggested_fix": "roll back"},
                        outcome="completed", reason="", engine="codex", model="gpt-5",
                        agent_run_id="arun_9", prompt_tokens=10, completion_tokens=5)
    card = rootcause.card_from(ans, {"id": "p1"}, {"problem": {"title": "t"}})
    assert card["status"] == "proposed" and card["confidence"] == 1.0
    assert card["summary"] == "bad config push → 5xx on checkout → 2 regions"
    assert card["evidence"][1] == {"kind": "link", "ref": "https://y", "title": ""}
    assert card["engine"] == "codex" and card["cost"]["tokens"] == 15
    empty = rootcause.card_from(agents.Answer({}, "", "", "codex", "", ""), {"id": "p"},
                                {"problem": {}})
    assert empty["status"] == "incomplete"


# ── feedback ──────────────────────────────────────────────────────────────────────────────────

def test_learning_text_has_no_metric_values_or_names():
    text = ("checkout-api 5xx at 8.2% for 40 minutes after config push r2026.12 by "
            "ops@northwind.example; Northwind saw 1,204 failures")
    got = feedback.learning_text(text, names=("Northwind",))
    assert "8.2" not in got and "1,204" not in got and "40 minutes" not in got
    assert "northwind" not in got.lower() and "config push" in got


def test_not_an_anomaly_tunes_the_series_by_window_or_sensitivity():
    st = VigilSettings()
    f = {"key": {"signal": "rps", "region": "eu-west-1", "service": "checkout",
                 "labels": [["zone", "a"]]}, "start": 10_000, "end": 13_600}
    ov = feedback._override_for(st, f, "maintenance", "week", "note")
    assert ov["match"] == {"signal": "rps", "region": "eu-west-1", "service": "checkout",
                           "labels": {"zone": "a"}}
    assert ov["exclude"] == [{"start": 9400, "end": 14_200, "reason": "maintenance",
                              "every": "week"}]
    sens = feedback._override_for(st, f, None, None, "n")
    assert sens["sensitivity"] == pytest.approx(4.0 * feedback.SENSITIVITY_STEP)
    merged = feedback._merge_override([ov], {**ov, "exclude": [{"start": 1, "end": 2}]})
    assert len(merged) == 1 and len(merged[0]["exclude"]) == 2
    VigilSettings.from_dict({"series_overrides": merged + [sens]})   # valid settings
