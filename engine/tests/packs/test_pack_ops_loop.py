"""THE PHASE 5 EXIT TEST (docs/packs/OPS.md, docs/packs/ROADMAP.md): on one pack app, an injected
fault is detected, fixed through a governed BOSS build and verified, automatically.

The app is the sample Case Management pack app (ops_sample_app.py): its metrics come from
running its own handler code, so the fault is a bad release and the fix is new code. The pack's
ops content is the real one (packs/case-management/ops/ops.yaml). Root cause runs on the
scripted conformance engine through Vigil's own ask; the build plays the governed pipeline's
gates (the app's own checks, review, a pull request that waits for a PERSON to merge it); the
deploy ships the merged release; verification reads the metric again. No model, no database,
no network, no containers."""
from __future__ import annotations

import pytest
import yaml

from boss_engine.vigil import companion as cp

from . import ops_sample_app as sample
from ._fixtures import REPO_ROOT

CASE_OPS = REPO_ROOT / "packs" / "case-management" / "ops" / "ops.yaml"
T0 = sample.EPOCH + 10 * sample.DAY + 10 * 3600          # a Thursday, 10:00 UTC


@pytest.fixture(autouse=True)
def scripted(monkeypatch):
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")


def _world(tmp_path, *, attempts=()):
    app = sample.SampleCaseApp(tmp_path / "app", now=T0)
    build = sample.ScriptedGovernedBuild(app, attempts=attempts)
    notified: list = []
    ledger = cp.MemoryLedger()
    comp = cp.Companion("case-management", yaml.safe_load(CASE_OPS.read_text()),
                        sample.ports_for(app, build, investigate=cp.scripted_investigator,
                                         notified=notified), ledger)
    return app, build, ledger, comp, notified


def _stages(ledger, inc_id):
    return [e["event"].split(".")[-1] for e in ledger.audit if e["incident"] == inc_id]


def test_an_injected_fault_is_detected_fixed_through_a_governed_build_and_verified(tmp_path):
    app, build, ledger, comp, _ = _world(tmp_path)

    # A healthy app raises nothing.
    assert comp.tick() == [] and ledger.incidents == {}

    # THE FAULT: a bad release goes out (case notes load one query per note).
    app.inject_fault("n_plus_one", "release r2: load case notes one by one")
    app.advance(30 * 60)
    comp.tick()
    incs = {i["task"]: i for i in ledger.incidents.values()}
    assert set(incs) == {"api-error-rate", "api-latency-p95"}      # both SLOs broke
    p95, err = incs["api-latency-p95"], incs["api-error-rate"]

    # DETECT -> ROOT CAUSE with evidence -> PROPOSED FIX -> GOVERNED CODE TASK, then it waits.
    assert p95["finding"]["kind"] == "threshold" and p95["finding"]["observed"] > 0.5
    assert p95["finding"]["archetype"] == "data_plane"
    card = p95["card"]
    assert "release r2" in card["cause"] and card["suggested_fix"]
    assert {"kind": "change", "ref": "r2", "title": "release r2: load case notes one by one"} \
        in card["evidence"]
    assert "Cause: deploy release r2" in p95["brief"]["instructions"]
    assert any("http_request_duration_p95_seconds <= 0.5" in a
               for a in p95["brief"]["acceptance_criteria"])
    # ONE CAUSE, ONE BUILD: the error-rate incident joined the p95 incident's code task.
    assert len(build.tasks) == 1
    ref = next(iter(build.tasks))
    assert {p95["build"]["ref"], err["build"]["ref"]} == {ref}
    # The build passed its gates and opened a PR: it waits for a person to merge it.
    assert build.tasks[ref]["state"] == "pr_open"
    assert all(g["ok"] for g in build.tasks[ref]["gates"])
    assert {p95["stage"], err["stage"]} == {"build_requested"}
    comp.tick()
    assert p95["stage"] == "build_requested" and build.deploys == []   # nothing merged, no deploy

    # A PERSON MERGES -> the loop deploys (once, for both incidents) and holds the metric.
    build.merge(ref)
    comp.tick()
    assert build.deploys == [ref] and {p95["stage"], err["stage"]} == {"deployed"}
    app.advance(10 * 60)
    comp.tick()
    assert p95["stage"] == "deployed"                  # the stability window is still running

    # VERIFY: the metric recovered, judged from the metric -> CLOSE.
    app.advance(25 * 60)
    comp.tick()
    for inc in (p95, err):
        assert inc["stage"] == "closed", inc["history"]
        assert inc["verification"]["recovered"] is True
        assert all(c["ok"] for c in inc["verification"]["checks"])
    assert p95["verification"]["last_value"] <= 0.5

    # AUDITED, in order, every stage.
    assert _stages(ledger, p95["id"]) == list(cp.STAGES)
    assert _stages(ledger, err["id"]) == list(cp.STAGES)
    kinds = [e["kind"] for e in ledger.evidence[p95["id"]]]
    assert kinds[:3] == ["signal", "rca_hypothesis", "remediation"] and "verification" in kinds

    # And nothing reopens on the next look.
    app.advance(30 * 60)
    assert comp.tick() == []


def test_a_fix_that_does_not_hold_is_investigated_again_and_then_verified(tmp_path):
    # The first build writes a fix that passes the app's own checks but leaves large cases slow.
    app, build, ledger, comp, _ = _world(tmp_path, attempts=[sample.fault_source("half_fix"),
                                                             sample.GOOD.read_text()])
    app.inject_fault("n_plus_one", "release r2: load case notes one by one")
    app.advance(30 * 60)
    comp.tick()
    for ref in list(build.tasks):
        build.merge(ref)
    comp.tick()
    app.advance(35 * 60)
    comp.tick()                                      # verification fails: not recovered
    p95 = next(i for i in ledger.incidents.values() if i["task"] == "api-latency-p95")
    assert p95["previous_builds"][0]["ref"] == "crun_sfix0001"
    assert p95["verification"]["recovered"] is False
    assert p95["attempts"] == 2 and p95["stage"] == "build_requested"
    assert len(build.tasks) == 2                     # a second governed build, still one cause
    build.merge("crun_sfix0002")
    comp.tick()
    app.advance(35 * 60)
    comp.tick()
    assert p95["stage"] == "closed" and p95["verification"]["recovered"] is True
    assert _stages(ledger, p95["id"]).count("detected") == 2


def test_a_fix_that_never_holds_escalates_to_a_person(tmp_path):
    app, build, ledger, comp, notified = _world(
        tmp_path, attempts=[sample.fault_source("half_fix")])
    app.inject_fault("n_plus_one", "release r2: load case notes one by one")
    app.advance(30 * 60)
    for _ in range(2):
        comp.tick()
        for ref, t in build.tasks.items():
            if t["state"] == "pr_open" and not t["merged"]:
                build.merge(ref)
        comp.tick()
        app.advance(35 * 60)
        comp.tick()
    p95 = next(i for i in ledger.incidents.values() if i["task"] == "api-latency-p95")
    assert p95["stage"] == "escalated" and p95["attempts"] == 2
    assert (["pack-admin"], p95["id"], "escalated") in notified


def test_a_build_the_gates_stop_escalates_and_never_deploys(tmp_path):
    # The candidate still does N+1 on a normal case: the app's own checks fail the build.
    app, build, ledger, comp, notified = _world(
        tmp_path, attempts=[sample.fault_source("n_plus_one")])
    app.inject_fault("n_plus_one", "release r2: load case notes one by one")
    app.advance(30 * 60)
    comp.tick()
    p95 = next(i for i in ledger.incidents.values() if i["task"] == "api-latency-p95")
    assert p95["stage"] == "escalated" and p95["build"]["state"] == "failed"
    assert build.deploys == [] and notified


def test_an_alert_volume_anomaly_is_found_against_its_seasonal_baseline_and_fixed(tmp_path):
    app, build, ledger, comp, _ = _world(tmp_path)
    app.inject_fault("duplicate_export", "release r2: dedupe alerts within each file")
    app.advance(3 * 3600)
    comp.tick()
    inc = next(i for i in ledger.incidents.values() if i["task"] == "alert-volume-anomaly")
    assert inc["finding"]["kind"].startswith("anomaly") and inc["finding"]["archetype"] == "async"
    assert inc["finding"]["start"] >= T0 - 3600
    assert "release r2" in inc["card"]["cause"]
    build.merge(inc["build"]["ref"])
    comp.tick()
    app.advance(90 * 60)
    comp.tick()
    assert inc["stage"] == "closed", inc["history"]
    assert _stages(ledger, inc["id"]) == list(cp.STAGES)


def test_sla_breach_risk_notifies_the_queue_owner_and_proposes_no_change(tmp_path):
    app, build, ledger, comp, notified = _world(tmp_path)
    app.due_soon, app.cleared_per_hour = 40.0, 7.0          # 40 due in 4h, 28 clearable
    comp.tick()
    inc = next(i for i in ledger.incidents.values() if i["task"] == "sla-breach-risk")
    assert inc["finding"]["breaches"] == 12
    assert inc["stage"] == "notified" and build.tasks == {}
    assert (["queue-owner", "mlro"], inc["id"], "investigated") in notified


def test_the_scripted_investigator_is_never_a_product_fallback(monkeypatch):
    monkeypatch.delenv("BOSS_SCRIPTED_ENGINE", raising=False)
    with pytest.raises(cp.CompanionError):
        cp.scripted_investigator("ROOT CAUSE.", {"problem": {}})


def test_a_deploy_policy_that_asks_a_person_is_waited_on_and_asked_once(tmp_path):
    app, build, ledger, comp, _ = _world(tmp_path)
    build.deploy_gate = True
    app.inject_fault("n_plus_one", "release r2: load case notes one by one")
    app.advance(30 * 60)
    comp.tick()
    build.merge("crun_sfix0001")
    comp.tick()
    comp.tick()
    incs = list(ledger.incidents.values())
    assert {i["stage"] for i in incs} == {"build_passed"} and build.deploys == []
    assert build.deploy_gate_asked == ["crun_sfix0001"]      # one plan, for both incidents
    build.deploy_gate_approved.add("crun_sfix0001")
    comp.tick()
    assert {i["stage"] for i in incs} == {"deployed"} and build.deploys == ["crun_sfix0001"]
    app.advance(35 * 60)
    comp.tick()
    assert {i["stage"] for i in incs} == {"closed"}
