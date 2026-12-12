"""#549 laptop re-test (a44b1e2a7), round 3 — unit tests (no database, no model).

1a  automatic root causes ended "failed": three Codex sessions at once were refused "429 Too
    Many Requests". A transient refusal is recognised (and run again, jobs.step); the final-answer
    turn is told the first run's tool results and notes, from the run's recorded messages.
4   dates, times and versions are never a [PHONE]; learnings keep release names (r2026.12).
5   the run header's totals include on-demand Investigate spend.
"""
from __future__ import annotations

import json

from boss_engine.vigil import feedback, jobs, redact
from boss_engine.vigil.agents import Answer

# The shape of arun_187567f4… on the laptop (Codex, failed after 7 tool calls): the messages
# hold the tool calls and their skill-invocation envelopes; there is no output text.
RECORDED = {
    "status": "failed", "output_text": "",
    "error": 'RuntimeError: codex CLI exited 1: {"type":"error","message":"exceeded retry '
             'limit, last status: 429 Too Many Requests"}',
    "messages": [
        {"role": "system", "content": "OPERATION VIGIL ROOT CAUSE ..."},
        {"role": "assistant", "content": "Checking the series and recent changes first.",
         "tool_calls": [{"id": "c1", "function": {"name": "vigil_series", "arguments":
                         '{"run_id": "vr_94c6", "finding_id": "fd54"}'}},
                        {"id": "c2", "function": {"name": "kg_precedent", "arguments":
                         '{"query": "checkout-api config push"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": json.dumps({
            "id": "skinv_f05f", "status": "succeeded", "permission_decision": "allow",
            "result": {"summary": "5xx ratio rose from 0.2% to 4.1% at 2026-12-10 08:35 in "
                                  "eu-central-1", "points": [[1, 0.002], [2, 0.041]]}})},
        {"role": "tool", "tool_call_id": "c2", "content": json.dumps({
            "id": "skinv_5713", "status": "succeeded",
            "result": {"matches": [{"title": "cfg-push/eu-central-1 raised 5xx before"}]}})},
    ],
    "transcript": [],
}


class _Conn:
    def __init__(self, row):
        self.row = row

    def execute(self, *a, **k):
        row = self.row

        class R:
            def mappings(self):
                return self

            def first(self):
                return row
        return R()


def test_a_rate_limited_run_is_recognised_as_transient():
    assert jobs.transient(RECORDED)
    assert not jobs.transient({**RECORDED, "error": "RuntimeError: tool vigil_series failed"})
    assert not jobs.transient({**RECORDED, "status": "completed"})


def test_the_final_answer_turn_is_told_what_the_first_run_found():
    notes = jobs.findings_of(_Conn(RECORDED), "arun_x")
    assert "Checking the series" in notes
    assert "vigil_series" in notes and "5xx ratio rose from 0.2% to 4.1%" in notes
    assert "cfg-push/eu-central-1 raised 5xx before" in notes
    assert "skinv_" not in notes                              # the envelope is dropped
    first = Answer({}, "", "", "codex", "m", "arun_x", summary="", answered=False)
    ask = jobs.final_ask(first, notes)
    assert "WHAT YOU FOUND" in ask and "4.1%" in ask and "(nothing was recorded)" not in ask


def test_the_notes_are_capped():
    big = {**RECORDED, "messages": [{"role": "tool", "tool_call_id": str(i),
                                     "content": "x" * 5000} for i in range(40)]}
    notes = jobs.findings_of(_Conn(big), "arun_x")
    assert len(notes) <= jobs.NOTES_CAP + 200 and "more not shown" in notes


def test_dates_times_and_versions_are_never_a_phone_number():
    out = redact.line("r2026.12 rolled out there on 2026-12-09 08:35; build 1.4.2, v1.2.3, "
                      "at 2026-12-09T08:35:00Z; call 415-555-0199; ip 10.0.0.1")
    for kept in ("r2026.12", "2026-12-09 08:35", "1.4.2", "v1.2.3", "2026-12-09T08:35:00Z"):
        assert kept in out, (kept, out)
    assert "415-555-0199" not in out and "10.0.0.1" not in out


def test_learnings_keep_release_names_and_drop_numbers():
    got = feedback.learning_text("Release r2026.12 of nginx-edge leaks worker memory; 5xx rose "
                                 "40% to 420 ms after v1.2.3", metric_names=("p95_latency_ms",))
    assert "r2026.12" in got and "v1.2.3" in got and "r2<n>" not in got
    assert "40%" not in got and "420" not in got


def test_the_run_header_totals_include_investigate_spend():
    from boss_engine.vigil.tasks import _totals

    steps = {"validate": {"tokens": 10_577, "cost_usd": 0.30},
             "root_cause": {"tokens": 130_882, "cost_usd": 0.36}}
    got = _totals(steps, {"investigate_tokens": 73_109, "investigate_usd": 0.43,
                          "agent_tokens": 214_568, "agent_usd": 1.0958})
    assert got["tokens"] == 214_568 and abs(got["cost_usd"] - 1.0958) < 1e-6
    assert got["investigate_usd"] == 0.43


def test_the_author_is_told_to_use_only_real_signal_ids():
    from boss_engine.vigil import skills as hs

    probs = hs.no_data_problems({"checks": [
        {"sli": "availability", "signal": "data_plane_availability_ratio", "returns_data": False,
         "note": "no data"},
        {"sli": "latency", "signal": "p95", "returns_data": False,
         "note": "timed out: the source did not answer"},
        {"sli": "errors", "signal": "e", "returns_data": True}]})
    assert len(probs) == 1 and "data_plane_availability_ratio" in probs[0]
    assert "vigil_signal_sets" in probs[0]
