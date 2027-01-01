"""Gap analysis and remediation: deterministic, no network, no model, no database."""
from __future__ import annotations

import pytest

from boss_engine.services.regulatory import gaps as gp
from boss_engine.services.regulatory.gaps import adapters, synthetic


def _gaps():
    return gp.analyze(**synthetic.analysis_inputs())


def _by_kind(gaps):
    return {g["kind"]: g for g in gaps}


def test_synthetic_change_yields_one_of_each():
    gaps = _gaps()
    assert sorted(g["kind"] for g in gaps) == ["IMPACTED", "STALE", "UNCOVERED"]
    k = _by_kind(gaps)
    assert k["UNCOVERED"]["obligation_id"] == "FRB-7.2"
    assert k["IMPACTED"]["obligation_id"] == "FRB-3.1"
    assert k["IMPACTED"]["code_links"] == ["services/incidents/report.py"]
    assert k["STALE"]["obligation_id"] == "FRB-5.4"
    assert k["UNCOVERED"]["severity"] == "high" and k["STALE"]["severity"] == "low"


def test_ids_are_stable_and_deterministic():
    assert [g["id"] for g in _gaps()] == [g["id"] for g in _gaps()]
    assert len({g["id"] for g in _gaps()}) == 3
    assert gp.gap_id("UNCOVERED", "X", "1", "2") != gp.gap_id("UNCOVERED", "X", "1", "3")


def test_proposed_mapping_does_not_cover():
    inputs = synthetic.analysis_inputs()
    assert _by_kind(gp.analyze(**inputs))["UNCOVERED"]["control_ids"] == []
    for m in inputs["mappings"]:
        m["status"] = "confirmed"
    assert "UNCOVERED" not in _by_kind(gp.analyze(**inputs))


def test_unmapped_removed_obligation_is_no_gap():
    inputs = synthetic.analysis_inputs()
    inputs["mappings"] = [m for m in inputs["mappings"] if m["obligation_id"] != "FRB-5.4"]
    assert "STALE" not in _by_kind(gp.analyze(**inputs))


def test_adapters_tolerate_extra_keys_and_shapes():
    diff = {"old_version": "a", "to": "b", "added": ["X-1"], "changed": [{"id": "X-2", "junk": 1}],
            "removed": {"X-3": {"obligation_id": "X-3", "extra": [1]}}, "unknown": True}
    m = [{"obligation": "X-2", "control": "C", "state": "approved", "weird": 1}, {"bad": 1}, "no"]
    g = gp.analyze(["X-1", {"id": "X-2", "future_field": {}}], diff, m, [{"key": "C", "x": 1}])
    assert {(x["kind"], x["obligation_id"]) for x in g} == {("UNCOVERED", "X-1"), ("IMPACTED", "X-2")}
    assert adapters.norm_diff(None)["added"] == {}
    assert gp.analyze(None, None, None) == []


def test_severity_modality_and_critical():
    d = {"added": [{"id": "A", "modality": "should"}, {"id": "B", "critical": True}]}
    s = {g["obligation_id"]: g["severity"] for g in gp.analyze([], d, [])}
    assert s == {"A": "medium", "B": "critical"}


class FakeStarter:
    def __init__(self):
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        return {"build_id": f"bld_{len(self.requests)}", "task_id": f"tsk_{len(self.requests)}"}


def _setup():
    store, starter = gp.GapStore(), FakeStarter()
    found = _gaps()
    store.put_gaps(found)
    return store, starter, _by_kind(found)


def test_config_is_tier2_code_is_tier2_normal_gates_and_payments_is_tier3():
    _, _, k = _setup()
    assert gp.classify(k["STALE"], "config")["risk_tier"] == 2
    assert gp.classify(k["STALE"], "config")["gates"] == "config_only"
    assert gp.classify(k["IMPACTED"], "code") == {
        **gp.classify(k["IMPACTED"], "code"), "risk_tier": 2, "gates": "standard"}
    assert gp.classify(k["UNCOVERED"], "config")["risk_tier"] == 3   # "payment" limits
    assert gp.classify(k["STALE"], "config", ["services/auth/login.py"])["risk_tier"] == 3
    with pytest.raises(ValueError):
        gp.classify(k["STALE"], "other")


def test_remediate_builds_through_starter_once_and_links():
    store, starter, k = _setup()
    link = gp.remediate_gap(k["IMPACTED"], starter=starter, store=store, actor="op")
    assert link["build_id"] == "bld_1" and link["obligation_id"] == "FRB-3.1"
    assert link["risk_tier"] == 2 and link["change_kind"] == "code"
    req = starter.requests[0]
    assert req["dedupe_key"] == f"regulatory-gap:{k['IMPACTED']['id']}"
    assert req["source"]["obligation_id"] == "FRB-3.1"
    assert gp.remediate_gap(k["IMPACTED"], starter=starter, store=store) is link
    assert len(starter.requests) == 1
    assert store.get(k["IMPACTED"]["id"])["status"] == "remediating"


def test_starter_without_build_id_is_refused_and_nothing_is_linked():
    store, _, k = _setup()
    with pytest.raises(ValueError):
        gp.remediate_gap(k["STALE"], starter=lambda r: {}, store=store)
    assert store.links == {}


def test_evidence_flows_back_to_the_obligation():
    store, starter, k = _setup()
    gid = k["IMPACTED"]["id"]
    gp.remediate_gap(k["IMPACTED"], starter=starter, store=store)
    gp.record_build_outcome(store, "bld_1", status="completed", pr_url="https://example.test/pr/1",
                            evidence=[{"kind": "test_report", "ref": "run-1"}])
    assert store.get(gid)["status"] == "resolved"
    c = gp.chain(store, gid)
    assert c["build_id"] == "bld_1" and c["pr_url"] == "https://example.test/pr/1"
    assert c["evidence"][0]["evidence"][0]["ref"] == "run-1"
    assert gp.record_build_outcome(store, "nope", status="completed") is None
    with pytest.raises(ValueError):
        gp.record_build_outcome(store, "bld_1", status="weird")


def test_failed_build_reopens_and_can_be_retried():
    store, starter, k = _setup()
    gid = k["STALE"]["id"]
    gp.remediate_gap(k["STALE"], starter=starter, store=store)
    gp.record_build_outcome(store, "bld_1", status="failed")
    assert store.get(gid)["status"] == "open" and store.evidence == {}
    assert gp.remediate_gap(k["STALE"], starter=starter, store=store)["build_id"] == "bld_2"


def test_task_intake_starter_uses_the_intake_path():
    calls = {}

    class Intake:
        def create_task(self, connection, **kw):
            calls.update(kw, connection=connection)
            return {"task_id": "tsk_x"}

    class Ctx:
        def __enter__(self): return "conn"
        def __exit__(self, *a): return False

    store, _, k = _setup()
    s = gp.TaskIntakeStarter(intake=Intake(), begin_fn=Ctx, project_id="p1")
    link = gp.remediate_gap(k["UNCOVERED"], starter=s, store=store)
    assert link["build_id"] == "tsk_x" and calls["risk_tier"] == 3 and calls["project_id"] == "p1"
    assert calls["dedupe_key"].startswith("regulatory-gap:")


def test_store_filters():
    store, _, _ = _setup()
    assert [g["kind"] for g in store.list(kind="stale")] == ["STALE"]
    assert len(store.list(status="open")) == 3 and store.list(severity="critical") == []
