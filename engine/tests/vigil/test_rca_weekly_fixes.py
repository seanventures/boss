"""Root cause and the weekly review, from the egress scorecard (v1.5.3):

1. root-cause context only from the task's own scope: the agent saw the demo fleet's "nginx-edge"
   while investigating an Envoy fleet. Where it came from: every Vigil agent run got the
   Operations project's memory and knowledge-graph quoted pack (every task's history, the demo's
   confirmed "nginx-edge memory leak" among it), and the shared root-cause role offered every
   health skill any task had given it (the demo fleet's too). Now: no project memory or pack for
   Vigil runs, only the task's own health skills, and no other app's deploy in its changes;
2. a weekly review keeps the stories that hold and says which it dropped and why;
3. the root-cause cap picks threshold-backed, severe, distinct problems first, and the ones it
   leaves out say "not investigated (cap N)";
4. a card says when there is no change feed: its cause is symptom-level;
5. a rerun's snapped period is said (tasks.snap_period).
No database, no model.
"""
from __future__ import annotations

import inspect
from datetime import datetime, timezone
from types import SimpleNamespace

from boss_engine.vigil import pipeline as pl
from boss_engine.vigil import rootcause as rc
from boss_engine.vigil import weekly_analysis as wa
from boss_engine.vigil.settings import VigilSettings
from boss_engine.vigil.store import LocalStore, RunFolder, run_prefix


def _folder(tmp_path, run="vr_rca"):
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    return RunFolder(LocalStore(tmp_path), run_prefix("org", "vt", "p1", run), run_id=run,
                     org_id="org", task_id="vt", period="p1", created_at=now, expires_at=now)


# ── 1. the task's own scope ────────────────────────────────────────────────────────────────────

def test_a_vigil_agent_is_offered_only_its_own_tasks_health_skills():
    from boss_engine.vigil.agents import WRITE_SKILLS, task_scoped_skills

    held = [{"id": "vigil.read"}, {"id": "knowledge.read"}, {"id": "health_fleet_health"},
            {"id": "health_egress"}, {"id": next(iter(WRITE_SKILLS))}]
    assert task_scoped_skills(held, ["health_egress"]) == ["vigil.read", "knowledge.read",
                                                           "health_egress"]
    assert "health_fleet_health" not in task_scoped_skills(held, [])


def test_a_vigil_agent_run_gets_no_project_memory_or_graph_pack():
    from boss_engine.services import agent_loop

    ctx = {"agent_step": {"role_key": "vigil_root_cause", "memory": False}}
    # No connection is touched: the project memory and the quoted pack are never read.
    assert agent_loop._with_memory(None, "operations", "BRIEF", "nginx-edge?", "arun", ctx) \
        == "BRIEF"
    from boss_engine.vigil import agents, jobs

    assert "memory=False" in inspect.getsource(agents._drive)
    assert "memory=False" in inspect.getsource(jobs.admit)


def test_agent_steps_marks_a_run_with_no_memory(monkeypatch):
    from boss_engine.services import agent_loop, agent_steps

    seen = {}
    for name, value in (("held_skills", lambda *_a, **_k: []),
                        ("choose_playbooks", lambda *_a, **_k: ([], [])),
                        ("linked_playbook", lambda *_a, **_k: None),
                        ("offered_servers", lambda *_a, **_k: [{"id": "s", "name": "t"}]),
                        ("agent_brief", lambda *_a, **_k: ""),
                        ("products_of", lambda *_a, **_k: {}),
                        ("_used_skills", lambda *_a, **_k: [])):
        monkeypatch.setattr(agent_steps, name, value)
    monkeypatch.setattr(agent_loop, "run_agent_loop",
                        lambda *_a, **kw: seen.update(kw["finalize_ctx"]["agent_step"])
                        or {"run_id": "arun", "status": "completed", "output_text": "{}"})
    agent_steps.run(None, SimpleNamespace(), "p", instructions="x", role_key="vigil_root_cause",
                    memory=False)
    assert seen.get("memory") is False


def _problem():
    return {"id": "P1", "start": 1_765_000_000, "end": 1_765_003_600, "regions": ["us-east"],
            "services": [], "signals": ["5xx-ratio"]}


def test_root_cause_changes_leave_out_another_apps_deploys(tmp_path):
    folder = _folder(tmp_path)
    p = _problem()
    folder.put("changes.json", pl.dumps({"configured": True, "changes": [
        {"kind": "deploy", "at": p["start"] - 600, "title": "nginx-edge to prod",
         "source": "boss:deployment_runs"},
        {"kind": "deploy", "at": p["start"] - 300, "title": "egress config v42",
         "source": "skill", "region": "us-east"}]}))
    facts = rc.context_for(None, folder, {"project_id": "operations"}, p,
                           {"title": "5xx", "findings": []})
    assert [c["title"] for c in facts["changes"]] == ["egress config v42"]


# ── 2. the weekly review keeps what holds ──────────────────────────────────────────────────────

RECORDS = {"finding/a": {"signal": "qdisc-backlog", "region": "us-central"},
           "trend/8": {"signal": "qdisc-tbf-drops"}}


def _answer(stories, status="completed"):
    return SimpleNamespace(engine="claude_code", model="m", agent_run_id="arun", status=status,
                           prompt_tokens=10, completion_tokens=5, cost_usd=0.3, reason="",
                           fields={"executive_summary": "A week.", "stories": stories})


GOOD = {"title": "us-central queue backpressure", "observed": {"region": "us-central",
                                                               "window_utc": "17:10-01:20"},
        "impact": "host-internal", "cause": {"mechanism": "queueing"}, "recovery": "unknown",
        "next_check": "check TBF drops", "confidence": "unresolved",
        "refs": ["finding/a", "trend/8/peak"]}


def test_a_story_answered_as_objects_with_a_sub_reference_is_kept():
    got = wa.validated(_answer([GOOD]), RECORDS)
    assert got["status"] == "completed"
    story = got["stories"][0]
    assert "us-central" in story["observed"] and "queueing" in story["cause"]
    assert [s["ref"] for s in story["sources"]] == ["finding/a", "trend/8"]


def test_a_bad_story_is_dropped_with_its_reason_not_the_whole_review():
    bad = {**GOOD, "title": "made up", "refs": ["finding/zzz"]}
    worse = {"title": "no fields"}
    got = wa.validated(_answer([GOOD, bad, worse]), RECORDS)
    assert got["status"] == "partial" and len(got["stories"]) == 1
    assert [d["story"] for d in got["dropped"]] == [2, 3]
    assert "does not hold: finding/zzz" in got["reason"] and "missing" in got["reason"]
    from boss_engine.vigil.render import weekly

    html = weekly.analysis_html(got)
    assert "Partial review" in html and "us-central queue backpressure" in html


def test_a_review_with_no_usable_story_says_why():
    got = wa.validated(_answer([{"title": "x", "refs": []}]), RECORDS)
    assert got["status"] == "incomplete" and "story 1" in got["reason"]
    cut = wa.validated(_answer([], status="failed"), RECORDS)
    assert cut["status"] == "incomplete" and "failed" in cut["reason"]


# ── 3. the cap: best first, and the rest said ──────────────────────────────────────────────────

def _card(pid, severity, signals, regions, threshold=False):
    return {"id": pid, "severity": severity, "verdict": "confirmed", "signals": signals,
            "regions": regions, "root_cause": None, "region_tier": 1,
            "findings": [{"kind": "threshold" if threshold else "anomaly",
                          "sev": 2 if threshold else None}]}


def test_the_cap_picks_threshold_backed_severe_and_distinct_problems_first():
    doc = {"problems": {"new": [
        _card("echo1", 95, ["5xx"], ["us-east"]),
        _card("echo2", 94, ["5xx"], ["us-east"]),
        _card("A06", 85, ["healthy-hosts"], ["us-east"], threshold=True),
        _card("A08", 82, ["qdisc-backlog"], ["us-central"], threshold=True),
        _card("A10", 90, ["5xx-by-host"], ["us-east"], threshold=True),
        _card("low", 40, ["x"], ["us-west"])]}}
    settings = VigilSettings()                    # auto_severity 80, cap 3
    assert rc.select(doc, settings) == ["A10", "A06", "A08"]
    assert rc.left_out(doc, settings) == ["echo1", "echo2"]      # "low" is under the bar


def test_a_problem_the_cap_left_out_says_so_and_can_be_investigated(tmp_path):
    from boss_engine.vigil import capabilities
    from boss_engine.vigil.render import html

    folder = _folder(tmp_path)
    assert rc.mark_not_investigated(folder, "P9", "cap 3")
    assert not rc.mark_not_investigated(folder, "P9", "cap 3")     # written once
    card = pl.read_json(folder, "rca/P9.json")
    assert card["status"] == rc.NOT_INVESTIGATED and card["summary"] == "Not investigated (cap 3)."
    assert "Not investigated (cap 3)" in html.root_cause_html(card)
    src = inspect.getsource(capabilities._root_cause_step)
    assert "left_out(" in src and "mark_not_investigated(" in src
    # A marker is never "reused" as a root cause by an Investigate.
    assert "existing.get(\"status\") != NOT_INVESTIGATED" in inspect.getsource(rc.investigate)


# ── 4. no change feed: say so ──────────────────────────────────────────────────────────────────

def _ans(fields):
    return SimpleNamespace(fields=fields, engine="claude_code", model="m", agent_run_id="arun",
                           status="completed", reason="", cost=lambda: {"usd": 0.4})


FIELDS = {"cause": "config distribution failure", "first_failure": "pushes rejected",
          "impact": "5xx on create_listener", "confidence": 0.7, "evidence": []}


def test_a_card_with_no_change_feed_says_its_cause_is_symptom_level():
    facts = {"problem": {"title": "A01"}, "change_feed": {"configured": False}}
    card = rc.card_from(_ans(FIELDS), {"id": "P1"}, facts)
    assert card["caveat"] == rc.NO_FEED_CAVEAT and "symptom-level" in card["caveat"]
    from boss_engine.vigil.render import html

    assert "symptom-level" in html.root_cause_html(card)
    with_feed = rc.card_from(_ans(FIELDS), {"id": "P1"},
                             {"problem": {"title": "A01"}, "change_feed": {"configured": True}})
    assert "caveat" not in with_feed
    assert "Name the CHANGE behind it" in rc.ASK


def test_a_task_has_a_change_feed_only_when_something_feeds_it():
    from boss_engine.vigil import changes

    period = {"start": 0, "end": 3600}
    assert not changes.configured(None, {"period": period, "health_model": {"skills": []}})
    assert changes.configured(None, {"period": period, "health_model": {"skills": [
        {"investigate": {"repos": [{"repo": "example/egress"}]}}]}})


# ── 5. the rerun's snapped period ──────────────────────────────────────────────────────────────

def test_a_snapped_period_says_what_was_asked_and_what_runs():
    from boss_engine.vigil.tasks import snap_period

    got = snap_period(1_765_000_130, 1_765_604_980, 300)
    assert got["snapped"] and got["start"] % 300 == 0 and got["end"] % 300 == 0
    assert got["requested"] == {"start": 1_765_000_130, "end": 1_765_604_980}
    assert "5-minute grid" in got["note"]
    same = snap_period(1_765_000_200, 1_765_605_000, 300)
    assert not same["snapped"] and "note" not in same



# ── #571 review ────────────────────────────────────────────────────────────────────────────────

def test_one_real_reference_beside_invented_ones_drops_the_story():
    mixed = {**GOOD, "title": "half made up", "refs": ["finding/a", "finding/invented"]}
    got = wa.validated(_answer([GOOD, mixed]), RECORDS)
    assert got["status"] == "partial" and len(got["stories"]) == 1
    assert got["dropped"][0]["story"] == 2
    assert "finding/invented" in got["dropped"][0]["why"]


def test_a_story_field_is_read_only_so_deep_and_so_long():
    deep = {"a": {"b": {"c": {"d": {"e": "too deep"}}}}}
    assert "too deep" not in wa._text(deep)
    assert len(wa._text("x" * 10_000)) == wa.TEXT_CHARS
    assert len(wa._text([str(i) for i in range(100)]).split("; ")) == 20


def test_knowledge_graph_answers_are_cut_to_the_tasks_scope():
    from boss_engine.services.agent_loop import kg_scoped_result

    answer = {"status": "succeeded", "result": {"output": {"hits": [
        {"node_id": "n1", "kind": "root_cause", "name": "nginx-edge worker memory leak"},
        {"node_id": "n2", "kind": "service", "name": "qdisc-backlog-bytes in us-central"}],
        "query": "leak"}}}
    got = kg_scoped_result(answer, ["qdisc-backlog-bytes", "us-central"])
    hits = got["result"]["output"]["hits"]
    assert [h["node_id"] for h in hits] == ["n2"]
    assert "1 knowledge-graph item" in got["outside_task_scope"]
    assert kg_scoped_result(answer, [])["result"]["output"]["hits"] == []


def test_every_vigil_agent_carries_its_tasks_graph_scope():
    from boss_engine.services import agent_loop
    from boss_engine.vigil import agents, jobs, validator

    scope = {"health_model": {"skills": [{"services": ["egress-lb"]}]},
             "signals": [{"id": "qdisc-backlog"}], "regions": [{"key": "us-central"}]}
    assert agents.kg_scope_of(scope) == ["egress-lb", "qdisc-backlog", "us-central"]
    assert "kg_scope=kg_scope_of(scope)" in inspect.getsource(rc.investigate)
    assert "kg_scope=agents.kg_scope_of(scope)" in inspect.getsource(validator.adjudicate)
    assert "kg_scope=kg_terms(doc)" in inspect.getsource(wa.generate)
    assert "kg_scope=" in inspect.getsource(jobs.admit)
    src = inspect.getsource(agent_loop.AgentStepToolSet.dispatch)
    assert "kg_scoped_result(result, scope_terms)" in src


def test_a_restricted_runs_cause_never_reaches_the_knowledge_graph(tmp_path, monkeypatch):
    from boss_engine.services import core
    from boss_engine.vigil import feedback, runs

    folder = _folder(tmp_path, "vr_restricted")
    folder.put("findings.jsonl", pl.jsonl([{"id": "f1", "key": {"signal": "s", "region": "r"}}]))
    folder.put("problems.json", pl.dumps({"problems": [
        {"id": "P1", "finding_ids": ["f1"], "services": ["egress-lb"]}]}))
    folder.put("rca/P1.json", pl.dumps({"problem_id": "P1", "status": "proposed",
                                        "cause": "conntrack table exhaustion", "confidence": 0.8}))
    written = []
    monkeypatch.setattr(feedback, "_record_learning", lambda *a, **k: written.append(a) or [])
    monkeypatch.setattr(feedback, "run_vocabulary", lambda *a, **k: {})
    monkeypatch.setattr(runs, "amend_open", lambda *a, **k: folder)
    monkeypatch.setattr(runs, "amend_close", lambda *a, **k: None)
    monkeypatch.setattr(core, "emit_event", lambda *a, **k: None)
    for restricted, expect in ((True, 0), (False, 1)):
        monkeypatch.setattr(runs, "row", lambda *a, **k: {"project_id": "operations",
                                                          "version": 1,
                                                          "restricted": restricted})
        folder.put("rca/P1.json", pl.dumps({"problem_id": "P1", "status": "proposed",
                                            "cause": "conntrack table exhaustion",
                                            "confidence": 0.8}))
        got = feedback.give(None, None, "org", "vr_restricted", actor="usr_a", target="problem",
                            target_id="P1", verdict="confirm")
        assert len(written) == expect, restricted
        if restricted:
            assert got["learning"]["edges"] == [] and "restricted" in got["learning"]["skipped"]
