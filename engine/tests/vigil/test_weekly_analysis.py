import pytest

from boss_engine.services.workflow_capability_runner import CapabilityWaitError
from boss_engine.vigil import weekly_analysis as review
from boss_engine.vigil.agents import AgentError, Answer
from boss_engine.vigil.render.weekly import analysis_html
from boss_engine.vigil.settings import RootCauseSettings


def document():
    return {"period": {"start": "Monday", "end": "Sunday"},
            "problems": {"new": [], "ongoing": [], "recurring": []},
            "incidents": [{"key": "OPS-7", "reported_impact": "Sessions reset",
                           "url": "https://issues.example/browse/OPS-7"}]}


def answer(ref="ticket/OPS-7"):
    story = dict(title="Recurring resets", observed="Repeated connection resets", impact="Sessions ended",
                 cause="Ticket attributes resets to restarts", recovery="Unverified",
                 next_check="Compare restarts with resets during the ticket window",
                 confidence="ticket-reported", refs=[ref])
    return Answer({"stories": [story], "executive_summary": "Sessions ended <early>"},
                  "ok", "", "codex", "configured-model", "agent7", 11, 9, 0.1, status="completed")


def test_review_uses_admitted_run_and_resolves_only_collected_evidence(monkeypatch):
    current = {"status": "none"}
    admitted = []
    monkeypatch.setattr(review.jobs, "state", lambda *args: current)
    monkeypatch.setattr(review.jobs, "admit", lambda *args, **kwargs: admitted.append(kwargs))
    settings = RootCauseSettings(engine="codex", model="configured-model")
    args = (None, None, "project", "run", document(), settings)
    with pytest.raises(CapabilityWaitError):
        review.generate(*args)
    current["status"] = "pending"
    with pytest.raises(CapabilityWaitError):
        review.generate(*args)
    assert len(admitted) == 1
    job = admitted[0]
    assert (job["key"], job["role"], job["model"]) == ("run:weekly:review", "root_cause", settings.model)
    assert "url" not in job["facts"]["findings"]["records"]["ticket/OPS-7"]
    current.update(status="ended", answer=answer())
    result = review.generate(*args)
    assert result["tokens"] == 20 and result["status"] == "completed"
    html = analysis_html(result)
    assert "Sessions ended &lt;early&gt;" in html
    assert "Compare restarts" in html and 'href="https://issues.example/browse/OPS-7"' in html
    assert "configured-model" in html and "agent7" in html


def test_incomplete_unsupported_or_scripted_analysis_never_presents_a_model_rca():
    evidence = review.packet(document())
    candidate = answer("ticket/OPS-99")
    assert review.validated(candidate, evidence)["status"] == "incomplete"
    candidate = answer()
    del candidate.fields["stories"][0]["next_check"]
    assert review.validated(candidate, evidence)["status"] == "incomplete"
    candidate = answer()
    candidate.engine = "scripted"
    assert review.validated(candidate, evidence)["status"] == "simulated"


def test_blocked_authority_and_budget_are_visible(monkeypatch):
    def denied(*args, **kwargs):
        raise AgentError("A standing grant is required")
    monkeypatch.setattr(review.jobs, "state", lambda *args: {"status": "none"})
    monkeypatch.setattr(review.jobs, "admit", denied)
    args = (None, None, "project", "run", document())
    assert "standing grant" in analysis_html(review.generate(*args, RootCauseSettings()))
    assert "budget" in analysis_html(review.generate(*args, RootCauseSettings(budget_usd=0)))


def test_peak_ref_resolves_to_a_time_scoped_panel():
    from urllib.parse import parse_qs, urlsplit
    from boss_engine.vigil.report_links import attach

    doc = document()
    doc.update(period={"start_ts": 0, "end_ts": 70000}, appendix={"inconclusive": [], "rejected": []},
               pattern_shifts=[], threshold_breaches={"spikes": [], "breaches": []},
               weekly_trends=[{"signal": "drops", "region": "east", "peak_ts": 12000,
                               "highest_series_sample": 27, "previous_series_max": 3}])
    attach(doc, {"dashboard": {"url": "https://metrics.example/d/ops"},
                 "signals": [{"id": "drops", "panel_id": 4}], "region_variable": "region"})
    record = review.packet(doc)["trend/1/peak"]
    assert record["start"] == "1970-01-01T03:20:00+00:00"
    assert record["highest_series_sample"] == 27
    assert parse_qs(urlsplit(record["url"]).query) == {
        "viewPanel": ["4"], "from": ["10200000"], "to": ["13800000"], "var-region": ["east"]}


def test_catalogue_reviews_root_causes_before_weekly_narrative_and_publication():
    from boss_engine.services.workflow_catalogue import _step
    from boss_engine.vigil import catalogue

    steps = {s["id"]: s for s in catalogue.entry(_step, lambda key: {"from_input": key})["steps"]}
    assert steps["impact"]["next"] == ["root_cause"]
    assert steps["root_cause"]["binding"]["inputs"]["prepare_report"] is True
    assert steps["root_cause"]["next"] == ["render"]
    assert steps["render"]["next"] == ["publish"]
    assert steps["publish"]["binding"]["inputs"]["report_version"] == {
        "from_step": "render", "field": "report_version"}
