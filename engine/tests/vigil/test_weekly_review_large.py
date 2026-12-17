"""The weekly review on a large week (egress AFTER runs, DP + Hosts: 46 and 41 problems, 460 and
380 findings, a 184 KB packet; the CLI engine timed out after 240 s on its one turn and the
report said only "the agent run ended 'failed'"). The packet is bounded (most severe first, the
rest counted), a failed review is retried ONCE on a smaller packet, and a review that still
fails says why. No database, no model."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from boss_engine.vigil import weekly_analysis as wa

T0 = 1_765_000_000


def _doc(problems=46, per=10, trends=100):
    probs = []
    for p in range(problems):
        probs.append({"id": f"P{p:02d}", "severity": 100 - p, "findings": [
            {"id": f"f{p:02d}-{i}", "signal": f"sig-{i}", "signal_title": f"Signal {i}",
             "region": "us-east", "start": "2026-12-08T04:00:00Z", "end": "2026-12-08T05:00:00Z",
             "kind": "anomaly", "verdict": "confirmed", "observed": 1.5, "expected": 1.0}
            for i in range(per)]})
    weekly = [{"signal": f"t{i}", "signal_title": f"Trend {i}", "region": "us-east",
               "current": 2.0 + i, "previous": 1.0, "change_pct": i, "excursion_days": i % 5,
               "peak_ts": T0 + i, "highest_series_sample": 3.0, "previous_series_max": 2.0,
               "trough_ts": T0 + i, "lowest_series_sample": 0.5, "previous_series_min": 0.7}
              for i in range(trends)]
    return {"period": {"start": "2026-12-07", "end": "2026-12-14"},
            "problems": {"new": probs, "ongoing": [], "recurring": []},
            "weekly_trends": weekly, "appendix": {"coverage": [{"region": "us-east"}]}}


def test_a_week_of_450_findings_makes_a_bounded_packet_most_severe_first():
    doc = _doc()
    assert sum(len(p["findings"]) for p in doc["problems"]["new"]) == 460
    full, small = wa.packet(doc, "full"), wa.packet(doc, "small")
    assert len(json.dumps(full)) <= wa.LIMITS["full"]["bytes"]
    assert len(json.dumps(small)) <= wa.LIMITS["small"]["bytes"] < wa.LIMITS["full"]["bytes"]
    found = [k for k in full if k.startswith("finding/")]
    assert len(found) <= wa.LIMITS["full"]["findings"]
    assert "finding/f00-0" in full and "finding/f45-0" not in full     # most severe first
    # The largest changes are kept, under their own numbers.
    assert "trend/100" in full or "trend/99" in full
    assert wa.omitted(doc, "full")["problems"] == 46 - wa.LIMITS["full"]["problems"]


class _Jobs:
    def __init__(self):
        self.rows = {}
        self.admitted = []

    def state(self, _c, _p, key, _fields):
        row = self.rows.get(key)
        if row is None:
            return {"status": "none", "answer": None}
        if row.get("answer") is None:
            return {"status": "pending", "answer": None}
        return {"status": "ended", "answer": row["answer"]}

    def find(self, _c, _p, key):
        return self.rows.get(key)

    def spent_on(self, *_a):
        return {"usd": 0.0}

    def admit(self, _c, _s, _p, *, key, facts, **_kw):
        self.rows[key] = {"answer": None, "error": ""}
        self.admitted.append((key, len(facts["findings"]["records"]), facts["findings"]["omitted"]))
        return "arun"


def _ended(status, error="", fields=None):
    return {"error": error, "answer": SimpleNamespace(
        engine="claude_code", model="sonnet", agent_run_id="arun", status=status,
        prompt_tokens=0, completion_tokens=0, cost_usd=0.0, reason="",
        fields=fields or {})}


GOOD = {"executive_summary": "A week.", "stories": [{
    "title": "us-east anomaly", "observed": "rise", "impact": "none known", "cause": "unknown",
    "recovery": "recovered", "next_check": "watch", "confidence": "unresolved",
    "refs": ["finding/f00-0"]}]}


@pytest.fixture()
def fake(monkeypatch):
    from boss_engine.services.workflow_capability_runner import CapabilityWaitError

    j = _Jobs()
    for name in ("state", "find", "spent_on", "admit"):
        monkeypatch.setattr(wa.jobs, name, getattr(j, name))
    rc = SimpleNamespace(engine="claude_code", model="sonnet", budget_usd=5.0)

    def run():
        try:
            return wa.generate(None, None, "operations", "vr_big", _doc(), rc)
        except CapabilityWaitError:
            return None
    return j, run


def test_a_failed_review_is_retried_once_on_a_smaller_packet_and_says_so(fake):
    j, run = fake
    assert run() is None                                   # the full review is admitted
    j.rows["vr_big:weekly:review"] = _ended("failed", "RuntimeError: claude CLI timed out after 240s")
    assert run() is None                                   # the smaller retry is admitted
    (full_key, full_n, _), (small_key, small_n, small_left) = j.admitted
    assert small_key.endswith(":small") and small_n < full_n and small_left["problems"] > 0
    j.rows[small_key] = _ended("completed", fields=GOOD)
    got = run()
    assert got["status"] == "completed" and got["packet"]["size"] == "small"
    assert "timed out after 240s" in got["retried"]
    from boss_engine.vigil.render import weekly

    html = weekly.analysis_html(got)
    assert "smaller packet" in html and "not given to it" in html


def test_a_review_that_fails_twice_says_why_never_silently(fake):
    j, run = fake
    run()
    j.rows["vr_big:weekly:review"] = _ended("failed", "RuntimeError: claude CLI timed out after 240s")
    run()
    j.rows["vr_big:weekly:review:small"] = _ended("failed", "RuntimeError: claude CLI timed out after 240s")
    got = run()
    assert got["status"] == "incomplete"
    assert "full review" in got["reason"] and "small review" in got["reason"]
    assert got["reason"].count("timed out after 240s") == 2
    assert len(j.admitted) == 2                            # one retry, never more


def test_a_good_first_review_is_not_retried(fake):
    j, run = fake
    run()
    j.rows["vr_big:weekly:review"] = _ended("completed", fields=GOOD)
    got = run()
    assert got["status"] == "completed" and "retried" not in got and len(j.admitted) == 1
