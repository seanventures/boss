"""#549 laptop re-test (a44b1e2a7), round 3 — unit tests (no database, no model).

1a  automatic root causes ended "failed": three Codex sessions at once were refused "429 Too
    Many Requests". A transient refusal is recognised (and run again, jobs.step); the final-answer
    turn is told the first run's tool results and notes, from the run's recorded messages.
4   dates, times and versions are never a [PHONE]; learnings keep release names (r2026.12).
5   the run header's totals include on-demand Investigate spend.
"""
from __future__ import annotations

import json

from boss_engine.vigil import agents, feedback, jobs, redact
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
    facts = jobs.final_facts(first, notes)
    # The findings are FENCED reference data, never part of the instructions (#550 review).
    assert "4.1%" not in ask and "vigil_findings" in ask
    assert "4.1%" in facts["findings"] and "findings" in agents.UNTRUSTED_FACTS
    block = agents.reference_block(facts)
    assert block.startswith("\n\nREFERENCE DATA — UNTRUSTED") and "4.1%" in block


def test_the_findings_are_redacted():
    leaky = {**RECORDED, "messages": [{"role": "tool", "tool_call_id": "c",
                                      "content": '{"result": "paged alice@example.com from '
                                                 '10.1.2.3 at 2026-12-10 08:35"}'}]}
    first = Answer({}, "", "", "codex", "m", "arun_x", summary="", answered=False)
    got = jobs.final_facts(first, jobs.findings_of(_Conn(leaky), "arun_x"))["findings"]
    assert "alice@example.com" not in got and "10.1.2.3" not in got and "2026-12-10 08:35" in got


def test_draft_facts_from_customer_systems_are_fenced():
    for k in ("signal_sets", "metric_sources", "signals"):
        assert k in agents.UNTRUSTED_FACTS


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


def test_engine_slots_default_to_one_for_cli_engines_and_are_configurable():
    import pytest

    from boss_engine.vigil import settings as vs
    from boss_engine.vigil import settings_store as ss

    d = vs.VigilSettings()
    assert vs.agent_slots(d, "codex") == 1 and vs.agent_slots(d, "claude_code") == 1
    assert vs.agent_slots(d, "openai") == vs.AGENT_SLOTS_API
    got = ss.to_settings({"parallelism": {"agent_slots": {"Codex": 2}}})
    assert vs.agent_slots(got, "codex") == 2
    with pytest.raises(ss.SettingsError):
        ss.to_settings({"parallelism": {"agent_slots": {"codex": 0}}})


def test_a_retry_waits_growing_backoff_or_the_providers_retry_after():
    from datetime import datetime, timedelta, timezone

    row = {"status": "failed", "error": "429 Too Many Requests",
           "updated_at": datetime.now(timezone.utc) - timedelta(seconds=90)}
    assert jobs.retry_wait_s(row, 1) == 60 and jobs.retry_wait_s(row, 2) == 120
    assert not jobs._too_soon(row, 1) and jobs._too_soon(row, 2)
    said = {**row, "error": "429 Too Many Requests; Retry-After: 300"}
    assert jobs.retry_wait_s(said, 1) == 300 and jobs._too_soon(said, 1)
