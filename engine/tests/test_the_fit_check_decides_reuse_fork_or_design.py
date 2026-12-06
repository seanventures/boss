"""THE FIT CHECK (BOSSAPP-1570; docs/design/DYNAMIC_WORKFLOW_DESIGN.md §1.1).

Helm's ONE Add project turn scores the top 3 offered workflows against the brief; CODE decides
reuse / fork / design. Enforced here, with no database and no model (a scripted turn):

- the decision as a table: boundaries 54/55/79/80, missing 0-3, an unaddable missing item;
- the thresholds are configurable and the `dynamic_workflow_design` switch, off, still records
  the verdict but only ever runs the closest standard;
- every runnable workflow is offered (no [:16] cut), each with its objective and capabilities,
  and none is cut by the turn's context cap even with the longest words;
- `_understand_words` with a fit list: still ONE turn, the verdict recorded on the picks, the
  closest standard picked; no model or a timeout records no fit;
- the 20-brief eval set (fixtures/workflow_fit_eval.json) through the same path.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from boss_engine.services import agent_decision, workflow_fit
from boss_engine.services.project_experience import add_project, understanding
from boss_engine.services.workflow_catalogue import CATALOGUE

EVAL = json.loads((Path(__file__).parent / "fixtures" / "workflow_fit_eval.json").read_text())
SETTINGS = SimpleNamespace(dynamic_workflow_design=1, workflow_fit_reuse_threshold=80,
                           workflow_fit_fork_threshold=55)
PALETTE = workflow_fit.palette_matcher(workflow_fit.palette_keys(None, ""))


def _flows() -> list[dict]:
    """The workflows a new project can run, shaped as add_project.workflows() returns them."""
    runnable = add_project.new_project_workflow_keys()
    return [{"key": e["key"], "name": e["name"], "detail": e.get("description"),
             "objective": e.get("objective"),
             "capabilities": workflow_fit.step_capabilities({"steps": e.get("steps") or []}),
             "steps": len(e.get("steps") or []), "approvals": 1}
            for e in CATALOGUE if e["key"] in runnable]


def _verdict(score, missing=(), **kw):
    return workflow_fit.fit_verdict([{"key": "w", "score": score, "missing": list(missing),
                                      "because": ""}], in_palette=kw.pop("in_palette", PALETTE),
                                    **kw)["verdict"]


# ── the decision, as a table ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("score,missing,verdict", [
    (80, [], "reuse"), (79, [], "design"), (100, [], "reuse"),
    (80, ["document"], "fork"), (79, ["document"], "fork"), (55, ["document"], "fork"),
    (54, ["document"], "design"), (55, [], "design"), (54, [], "design"),
    (70, ["document", "security_review"], "fork"),
    (70, ["document", "security_review", "notify"], "design"),
    (95, ["document", "security_review", "notify"], "design"),
    (0, [], "design"),
])
def test_the_verdict_is_computed_from_the_score_and_what_is_missing(score, missing, verdict):
    assert _verdict(score, missing) == verdict


def test_a_missing_item_nothing_in_the_palette_can_do_turns_a_fork_into_a_design():
    assert _verdict(70, ["document"]) == "fork"
    assert _verdict(70, ["document", "quantum_annealing"]) == "design"
    got = workflow_fit.fit_verdict([{"key": "w", "score": 70, "missing": ["Security review"],
                                     "because": ""}], in_palette=PALETTE)
    assert got["verdict"] == "fork" and got["unaddable"] == []   # names match as snake_case


def test_no_usable_fit_is_todays_behaviour_a_reuse_of_the_pick():
    assert workflow_fit.fit_verdict([])["verdict"] == "reuse"
    assert workflow_fit.shape_fit("nonsense", ["a"]) == []
    assert workflow_fit.shape_fit([{"key": "not_offered", "score": 99}], ["a"]) == []


def test_thresholds_are_configurable():
    assert _verdict(70, [], reuse_threshold=70) == "reuse"
    assert _verdict(50, ["document"], fork_threshold=50) == "fork"
    assert _verdict(60, ["document"], fork_threshold=65) == "design"
    custom = SimpleNamespace(dynamic_workflow_design=1, workflow_fit_reuse_threshold=90,
                             workflow_fit_fork_threshold=40)
    assert workflow_fit.thresholds_for(None, None, custom) == {"enabled": True, "reuse": 90,
                                                                "fork": 40}
    # A fork threshold above the reuse one is capped, so "Fits with changes" stays reachable.
    odd = SimpleNamespace(dynamic_workflow_design=1, workflow_fit_reuse_threshold=60,
                          workflow_fit_fork_threshold=70)
    assert workflow_fit.thresholds_for(None, None, odd)["fork"] == 60


def test_the_knobs_are_project_settings_on_the_govern_board():
    from boss_engine.config import Settings
    from boss_engine.services import govern_view, project_settings as ps

    for key in (workflow_fit.SWITCH_KEY, workflow_fit.REUSE_KEY, workflow_fit.FORK_KEY):
        assert key in ps.KNOBS and key in govern_view.ENFORCED and key in govern_view.EXPLAIN
        assert ps.KNOBS[key]["attr"] in Settings.model_fields
    assert workflow_fit.SWITCH_KEY in govern_view.SWITCHES
    defaults = {k: Settings.model_fields[k].default for k in
                ("dynamic_workflow_design", "workflow_fit_reuse_threshold",
                 "workflow_fit_fork_threshold")}
    assert defaults == {"dynamic_workflow_design": 1, "workflow_fit_reuse_threshold": 80,
                        "workflow_fit_fork_threshold": 55}


def test_the_switch_off_records_the_verdict_and_runs_the_closest_standard():
    fit = workflow_fit.shape_fit(EVAL["briefs"][16]["scripted_fit"], [w["key"] for w in _flows()])
    off = workflow_fit.thresholds_for(None, None, SimpleNamespace(
        dynamic_workflow_design=0, workflow_fit_reuse_threshold=80, workflow_fit_fork_threshold=55))
    assert off["enabled"] is False
    decided = workflow_fit.fit_verdict(fit, reuse_threshold=80, fork_threshold=55,
                                       in_palette=PALETTE)
    kept = workflow_fit.record(fit, decided, thresholds=off, runs="data_migration",
                               names={"data_migration": "Data Migration"})
    assert kept["verdict"] == "design" and kept["label"] == "Doesn't fit"
    assert kept["outcome"] == "reuse" and kept["runs"] == "data_migration"
    assert kept["switch"] is False and "is off" in kept["note"] and "Data Migration" in kept["note"]


def test_labels_are_words_for_the_verdict_not_numbers():
    assert [workflow_fit.label_for(v) for v in ("reuse", "fork", "design")] == [
        "Fits well", "Fits with changes", "Doesn't fit"]
    # 84 with a step missing is a fork: "Fits with changes", never "Fits well".
    fit = [{"key": "a", "score": 84, "missing": ["document"], "because": ""}]
    decided = workflow_fit.fit_verdict(fit, in_palette=PALETTE)
    kept = workflow_fit.record(fit, decided, thresholds={"enabled": True, "reuse": 80, "fork": 55},
                               runs="a", names={})
    assert kept["verdict"] == "fork" and kept["label"] == "Fits with changes"


def test_shape_fit_keeps_offered_keys_best_first_top_three_bounded():
    got = workflow_fit.shape_fit([
        {"key": "a", "score": 40, "missing": "x, y", "because": " why "},
        {"key": "b", "score": "93.6", "missing": ["m"] * 9},
        {"key": "zz", "score": 99},                      # not offered
        {"key": "a", "score": 99},                       # a repeat
        {"key": "c", "score": 140, "missing": [f"m{i}" for i in range(9)]},
        {"key": "d", "score": 10}, {"key": "e", "score": None}], ["a", "b", "c", "d", "e"])
    assert [(f["key"], f["score"]) for f in got] == [("c", 100), ("b", 94), ("a", 40)]
    assert got[0]["missing"] == ["m0", "m1", "m2", "m3"] and got[1]["missing"] == ["m"]
    assert got[2]["missing"] == ["x", "y"] and got[2]["because"] == "why"


def test_a_record_sent_back_by_a_client_is_reshaped_never_stored_as_given():
    sent = {"top": [{"key": "a", "score": 70, "missing": ["document"], "because": "b"}],
            "verdict": "fork", "best": "a", "score": 70, "label": "Fits with changes",
            "missing": ["document"], "runs": "a", "outcome": "design", "note": "x" * 5000,
            "evil": {"nested": "blob"}, "thresholds": {"reuse": 80, "fork": 55}}
    kept = workflow_fit.clean_record(sent)
    assert "evil" not in kept and len(kept["note"]) == 300 and kept["outcome"] == "reuse"
    assert workflow_fit.clean_record({**sent, "verdict": "anything"}) is None
    assert workflow_fit.clean_record("nope") is None


# ── what Helm is asked ──────────────────────────────────────────────────────────────────────

def test_the_turn_asks_for_a_scored_fit_with_a_rubric():
    assert add_project.BRIEF_ARGUMENTS["properties"]["fit"] is workflow_fit.FIT_ARGUMENT
    assert "90-100" in add_project.SYSTEM and "below 40" in add_project.SYSTEM
    assert "verdict" not in json.dumps(workflow_fit.FIT_ARGUMENT)   # code decides, not the model


def _scripted(monkeypatch, arguments, seen, *, decided=True, refused=None):
    def turn(connection, settings, project_id, **kw):
        seen.append(kw)
        return SimpleNamespace(decided=decided, action="brief", arguments=arguments,
                               refused=refused, error=None, reason=None, by={"engine": "scripted"},
                               cost_usd_micros=0, status="decided" if decided else "refused")
    monkeypatch.setattr(understanding, "turn", turn)


def _understand(words, flows, settings=SETTINGS):
    return add_project._understand_words(  # noqa: SLF001
        None, settings, "p1", words=words, hint="", previous=None, pinned=None, catalogue=[],
        stacks=[], workflows=flows, actor="t", adapter=None, decider=None, seconds=5, ticket=None)


def test_every_runnable_workflow_is_offered_whole_with_objective_and_capabilities(monkeypatch):
    flows = _flows()
    assert len(flows) >= 20, "the catalogue offers 20 or more to a new project"
    seen: list = []
    _scripted(monkeypatch, {"title": "T", "must_haves": ["m"], "done_when": "d"}, seen)
    longest = "w " * (add_project.MAX_TEXT // 2)
    _understand(longest, flows)
    offered = seen[0]["context"]["offered_workflows"]
    assert [w["key"] for w in offered] == [w["key"] for w in flows]     # no [:16] cut
    for w in offered:
        assert w["objective"] and w["capabilities"], w["key"]
        assert len(w["objective"]) <= 120
    assert "security_review" in seen[0]["context"]["offered_palette"]
    # The turn's context cap never cuts a workflow off, even after the longest words.
    shown = agent_decision._context_block(seen[0]["context"], seen[0]["context_limit"])  # noqa: SLF001
    assert "(truncated)" not in shown
    for w in flows:
        assert f'"key": "{w["key"]}"' in shown, w["key"]


def test_understand_with_a_fit_list_is_one_turn_and_records_the_verdict(monkeypatch):
    flows = _flows()
    seen: list = []
    brief = next(b for b in EVAL["briefs"] if b["n"] == 17)
    _scripted(monkeypatch, {"title": "Loan pipeline", "must_haves": ["mask PII"], "done_when": "d",
                            "workflow": {"key": "data_migration", "because": "data"},
                            "fit": brief["scripted_fit"]}, seen)
    out = _understand(brief["brief"], flows)
    assert len(seen) == 1, "the fit check adds no model call"
    assert out["status"] == "ok"
    fit = out["picks"]["fit"]
    assert fit["verdict"] == "design" and fit["best"] == "data_migration" and fit["score"] == 48
    assert [f["key"] for f in fit["top"]] == ["data_migration", "standard_product_delivery",
                                               "compliance_release"]
    assert fit["missing"] == ["pii_scan", "model_scoring", "drift_monitor"]
    assert fit["label"] == "Doesn't fit"
    # Not built yet: the closest standard runs, and the note says why.
    assert out["picks"]["workflow"]["key"] == "data_migration"
    assert fit["runs"] == "data_migration" and fit["outcome"] == "reuse"
    assert "design meeting" in fit["note"] and "Data / Migration Change" in fit["note"]


def test_helm_picked_no_workflow_the_best_scored_one_runs(monkeypatch):
    seen: list = []
    _scripted(monkeypatch, {"title": "T", "must_haves": ["m"], "done_when": "d",
                            "fit": [{"key": "fast_fix", "score": 95, "missing": [],
                                     "because": "fix it"}]}, seen)
    out = _understand("Checkout returns 500 on coupons, fix it", _flows())
    assert out["picks"]["workflow"] == {"key": "fast_fix", "because": "fix it"}
    assert out["picks"]["fit"]["verdict"] == "reuse" and out["picks"]["fit"]["note"] is None


def test_an_answer_without_fit_keeps_todays_pick_and_records_nothing(monkeypatch):
    seen: list = []
    _scripted(monkeypatch, {"title": "T", "must_haves": ["m"], "done_when": "d",
                            "workflow": {"key": "minor_feature", "because": "small"}}, seen)
    out = _understand("add a CSV export", _flows())
    assert out["picks"]["workflow"]["key"] == "minor_feature" and out["picks"]["fit"] is None


def test_no_model_records_no_fit_and_the_default_is_used(monkeypatch):
    seen: list = []
    _scripted(monkeypatch, {}, seen, decided=False, refused="no model")
    out = _understand("a task tracker", _flows())
    assert out["status"] == "no_model"
    assert out["picks"]["workflow"] is None and "fit" not in out["picks"]


def test_a_broken_fit_never_breaks_understanding(monkeypatch):
    seen: list = []
    _scripted(monkeypatch, {"title": "T", "must_haves": ["m"], "done_when": "d",
                            "fit": [{"key": "fast_fix", "score": 90}]}, seen)

    def boom(*_a, **_k):
        raise RuntimeError("settings unreadable")

    monkeypatch.setattr(workflow_fit, "thresholds_for", boom)
    out = _understand("fix it", _flows())
    assert out["status"] == "ok" and out["picks"]["fit"] is None


# ── the eval set ────────────────────────────────────────────────────────────────────────────

def test_the_eval_set_has_twenty_labelled_briefs_over_offered_workflows():
    keys = {w["key"] for w in _flows()}
    briefs = EVAL["briefs"]
    assert [b["n"] for b in briefs] == list(range(1, 21))
    assert {b["expected"] for b in briefs} == {"reuse", "fork", "design"}
    for b in briefs:
        assert b["expect_key"] in keys, b["n"]
        assert {f["key"] for f in b["scripted_fit"]} <= keys, b["n"]
        if b["expected"] == "design":
            assert b["design_must_hold"], b["n"]


@pytest.mark.parametrize("brief", EVAL["briefs"], ids=lambda b: f"brief{b['n']}")
def test_each_eval_brief_reaches_its_labelled_verdict_on_the_scripted_engine(monkeypatch, brief):
    extra = set(brief.get("palette_extra") or [])
    if extra:
        real = workflow_fit.palette_keys
        monkeypatch.setattr(workflow_fit, "palette_keys",
                            lambda *a, **k: real(*a, **k) | extra)
    seen: list = []
    _scripted(monkeypatch, {"title": brief["brief"][:60], "must_haves": [brief["brief"]],
                            "done_when": "d", "fit": brief["scripted_fit"]}, seen)
    out = _understand(brief["brief"], _flows())
    fit = out["picks"]["fit"]
    assert len(seen) == 1
    assert fit["verdict"] == brief["expected"], (brief["n"], fit)
    assert fit["best"] == brief["expect_key"]
    # Whatever the verdict, today the closest standard runs.
    assert out["picks"]["workflow"]["key"] == brief["expect_key"] == fit["runs"]
