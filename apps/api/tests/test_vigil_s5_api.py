"""Operation Vigil S5 end to end through the HTTP surface (BOSSAPP-1677), on the seeded demo
fleet, with every agent on the scripted conformance engine (no model is called):

  settings   the validator and root-cause engines are set apart from BOSS's routing; Codex with
             a model it lists is accepted, another engine's model refused
  skill      the demo health skill is imported from a file, normalised by the skill-author agent,
             checked against live data, proposed as a diff, and goes live only when a person
             approves it (v1)
  task       references the skill by key; a rerun of the demo's final week runs the workflow:
             v1 report -> validation (deterministic checks; the validator agent on the
             disagreements) -> impact (a fake ticket source with two customers' "connection
             reset" tickets on checkout) -> root cause (scripted) -> report v2 with the
             root-cause cards and the matched tickets
  feedback   confirming the checkout root cause writes it to the knowledge graph without
             numbers or customer names; "not an anomaly" adds an exclusion for that series
  on demand  Investigate one problem -> v3; the report endpoint serves the newest version

Heavy (loads 5 weeks of a 6-region, 2-service fleet): run under ~/boss-ops/heavy.sh.
"""
from __future__ import annotations

import json
import time

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings

END = 1_765_411_200          # a Thursday 00:00 UTC (as the S4 e2e)
REGIONS = ("na-east-1", "eu-west-1", "ap-south-1", "sa-east-1", "na-west-1", "eu-central-1")
SERVICES = ("nginx-edge", "checkout-api")


@pytest.fixture()
def org(engine):
    org_id = str(get_settings().default_org_id)

    def wipe():
        with engine.begin() as c:
            c.execute(text("DELETE FROM vigil_task_runs WHERE org_id = :o"), {"o": org_id})
            c.execute(text("DELETE FROM workflow_schedules WHERE id IN (SELECT schedule_id FROM "
                           "vigil_tasks WHERE org_id = :o)"), {"o": org_id})
            for t in ("vigil_tasks", "vigil_signal_sets", "vigil_sources", "vigil_runs",
                      "vigil_regions", "vigil_region_groups", "vigil_settings"):
                c.execute(text(f"DELETE FROM {t} WHERE org_id = :o"), {"o": org_id})
    wipe()
    yield org_id
    wipe()


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "vigil_store", "local")
    monkeypatch.setattr(get_settings(), "vigil_root", str(tmp_path / "vigil"))


@pytest.fixture()
def fakes(monkeypatch):
    """The scripted engine, a ticket source seeded with the demo incident's tickets, and a log
    source with the checkout burst's lines."""
    from boss_engine.services.telemetry_source import LogEvent
    from boss_engine.vigil import impact, logs
    from boss_engine.vigil.demo import plan

    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    burst = next(lab for lab in plan(END).labels if lab.type == "error_burst")
    tickets = [
        impact.Ticket("SUP-4101", "Checkout fails with connection reset", burst.start + 600,
                      provider="fake", components=["Checkout"],
                      text="Northwind: our shoppers cannot pay", customer="Northwind"),
        impact.Ticket("SUP-4102", "Payment page: connection reset by peer", burst.start + 1500,
                      provider="fake", text="Contoso reports failures in Frankfurt",
                      customer="Contoso"),
        impact.Ticket("SUP-4103", "Invoice PDF has the wrong logo", burst.start - 3 * 86400,
                      provider="fake"),
    ]
    monkeypatch.setattr(impact, "SOURCES", [lambda ctx, lo, hi: [
        t for t in tickets if lo <= t.created_at <= hi]])

    def demo_logs(connection, project_id, spec, start, end):
        if spec.get("source") != "demo-logs":
            return None
        out = []
        for t in range(int(start), int(end), 60):
            in_burst = burst.start <= t < burst.end
            msg = (f"upstream connection reset by peer while reading response from "
                   f"10.0.{t % 7}.{t % 200}:8080 req_id={t}" if in_burst
                   else f"GET /cart 200 in {t % 90} ms")
            out.append(LogEvent(ts=float(t), message=msg, service="checkout-api",
                                level="error" if in_burst else "info"))
        return out

    monkeypatch.setattr(logs, "SOURCES", [demo_logs])
    return {"burst": burst, "tickets": tickets}


class _Ctx:
    def __init__(self, eng):
        self._engine = eng

    def begin(self):
        return self._engine.begin()


def _drive(eng, project_id: str, run_id: str, budget_s: float = 3600) -> str:
    from boss_engine.services import workflow_capability_runner as runner

    t0 = time.monotonic()
    status = "running"
    while time.monotonic() - t0 < budget_s:
        with eng.begin() as c:
            c.execute(text("UPDATE workflow_step_runs SET run_after = now() - interval '1 second' "
                           "WHERE workflow_run_id = :r AND status IN ('ready', 'waiting', "
                           "'pending') AND run_after > now()"), {"r": run_id})
            runner.tick(c, _Ctx(eng), project_id=project_id)
            status = c.execute(text("SELECT status FROM workflow_runs WHERE id = :r"),
                               {"r": run_id}).scalar()
        if status not in ("running", "validating", "waiting"):
            return str(status)
    return str(status)


def _setup(client, engine, ops):
    from boss_engine.vigil.demo import demo_dashboard, load_demo, regions_catalogue

    load_demo(engine, ops, end=END, weeks=5, regions=REGIONS, services=SERVICES)
    for name, tier in (("Big-6", 0), ("Frontier", 2), ("EU", None)):
        assert client.post("/v1/vigil/groups", json={"name": name, "tier": tier}).status_code \
            == 201
    for r in regions_catalogue():
        if r["key"] in REGIONS:
            got = client.post("/v1/vigil/regions", json={k: r[k] for k in (
                "key", "display_name", "tier", "traffic_weight", "groups")})
            assert got.status_code == 201, got.text
    src = client.post("/v1/vigil/sources", json={"name": "Demo floor", "kind": "boss_floor",
                                                 "config": {"project_id": ops,
                                                            "scrape_interval_s": 300}})
    assert src.status_code == 201, src.text
    sset = client.post("/v1/vigil/signal-sets/import", json={"dashboard": demo_dashboard(),
                                                             "name": "Demo fleet"})
    assert sset.status_code == 201, sset.text
    return src.json()["source"], sset.json()["signal_set"]


def test_engines_are_set_apart_and_codex_takes_a_model_it_lists(client, org, store):
    client.post("/v1/vigil/operations-project")
    ok = client.put("/v1/vigil/settings", json={"settings": {
        "root_cause": {"engine": "codex", "model": "gpt-5.2-codex"},
        "validator": {"engine": "claude_code", "model": ""}}})
    assert ok.status_code == 200, ok.text
    eff = client.get("/v1/vigil/settings").json()["effective"]
    assert eff["root_cause"]["engine"] == "codex" and eff["root_cause"]["model"] == "gpt-5.2-codex"
    bad = client.put("/v1/vigil/settings", json={"settings": {
        "root_cause": {"engine": "codex", "model": "opus"}}})
    assert bad.status_code == 422 and "opus" in bad.text


def test_the_demo_task_runs_end_to_end_with_agents_tickets_root_cause_and_feedback(
        client, engine, org, store, fakes):
    from boss_engine.services.knowledge_graph import KnowledgeGraphService
    from boss_engine.vigil import pipeline as pl
    from boss_engine.vigil import runs
    from boss_engine.vigil import skills as hs
    from boss_engine.vigil.store import RunFolder

    ops = client.post("/v1/vigil/operations-project").json()["project"]["project_id"]
    src, sset = _setup(client, engine, ops)
    put = client.put("/v1/vigil/settings", json={"settings": {
        "validator": {"engine": "scripted", "model": ""},
        "root_cause": {"engine": "scripted", "model": "", "auto_severity": 0,
                       "max_per_run": 12, "budget_usd": 5.0}}})
    assert put.status_code == 200, put.text

    # The demo health skill, imported from a file with a log source for checkout.
    text_ = hs.demo_skill_text().replace(
        "  tickets:\n",
        "  logs:\n    - {service: checkout-api, source: demo-logs, query: '{app=\"checkout\"}'}\n"
        "  tickets:\n", 1)
    got = client.post("/v1/vigil/health-skills/import", json={
        "text": text_, "source_id": src["id"], "signal_set_id": sset["id"], "as_of": END})
    assert got.status_code == 202, got.text
    proposal = got.json()["proposal"]
    assert proposal["status"] == "pending" and proposal["skill_key"] == "health_demo_fleet"
    assert proposal["review"]["by"].startswith("agent:vigil_skill_author")
    live = {c["sli"]: c for c in proposal["live"]["checks"]}
    assert live["availability"]["returns_data"] and live["latency"]["returns_data"], live
    assert client.get("/v1/vigil/health-skills").json()["skills"] == []
    approved = client.post(f"/v1/decisions/{proposal['decision_id']}/approve",
                           json={"actor": "ceo", "note": "looks right"})
    assert approved.status_code == 200, approved.text
    listed = client.get("/v1/vigil/health-skills").json()["skills"]
    assert [(s["skill_key"], s["version"]) for s in listed] == [("health_demo_fleet", 1)]

    task = client.post("/v1/vigil/tasks", json={"definition": {
        "name": "Weekly fleet health", "signal_set_id": sset["id"], "source_id": src["id"],
        "region_selector": {"groups": ["Big-6", "Frontier"]},
        "health_model": {"standard": True, "skills": [{"skill_key": "health_demo_fleet"}]}}})
    assert task.status_code == 201, task.text
    tid = task.json()["task"]["id"]
    started = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={"period": {"end": END}})
    assert started.status_code == 202, started.text
    wrun = started.json()["run"]["workflow_run_id"]
    status = _drive(engine, ops, wrun)
    with engine.begin() as c:
        steps = {r["step_id"]: dict(r) for r in c.execute(text(
            "SELECT step_id, status, last_error, output FROM workflow_step_runs "
            "WHERE workflow_run_id = :r AND iteration = 0"), {"r": wrun}).mappings()}
    assert status == "completed", {k: (v["status"], v["last_error"]) for k, v in steps.items()}
    vrid = steps["scope"]["output"]["vigil_run_id"]
    rc_out = steps["root_cause"]["output"]
    assert rc_out["investigated"] and rc_out["report_version"] == 2, rc_out

    with engine.begin() as c:
        row = runs.row(c, vrid)
    assert row["version"] == 2 and row["status"] == "complete"
    store_, prefix = runs.folder_of(get_settings(), row)
    folder = RunFolder(store_, prefix, run_id=vrid, org_id=org, task_id=tid,
                       period=prefix.split("/")[2], created_at=row["created_at"],
                       expires_at=row["expires_at"])
    v1, v2 = pl.read_json(folder, "report/v1.json"), pl.read_json(folder, "report/v2.json")
    assert v1 and v2 and v1["version"] == 1 and v2["version"] == 2
    assert v2["appendix"]["health_models"] and any(
        m.get("name") == "demo-fleet" and str(m.get("version")) == "1"
        for m in v2["appendix"]["health_models"]), v2["appendix"]["health_models"]
    verdicts = pl.read_jsonl(folder, "validation.jsonl")
    assert verdicts and all({c["check"] for c in v["checks"]} >= {"requery", "changepoint",
                                                                  "coverage", "baseline",
                                                                  "changes", "exclusions"}
                            for v in verdicts)
    adjudicated = [v for v in verdicts if v.get("adjudicated_by")]
    assert all(v["cost"]["engine"] == "scripted" for v in adjudicated)

    cards = [c for k in ("new", "ongoing", "recurring") for c in v2["problems"][k]]
    burst = fakes["burst"]
    checkout = next(c for c in cards if "checkout-api" in c["services"]
                    and "eu-central-1" in c["regions"]
                    and any(f["signal"] == "data-plane-5xx-ratio" for f in c["findings"]))
    assert sorted(t["key"] for t in checkout["tickets"]) == ["SUP-4101", "SUP-4102"], checkout["tickets"]
    reasons = " ".join(r for t in checkout["tickets"] for r in t["reasons"])
    assert "checkout" in reasons and "connection reset" in reasons
    rc = checkout["root_cause"]
    assert rc and rc["status"] == "proposed" and rc["cause"] and rc["first_failure"], rc
    assert rc["engine"] == "scripted" and rc["context"]["log_templates"] >= 1
    assert rc["context"]["tickets"] == 2
    assert v2["appendix"]["cost"]["root_cause"]["problems"] >= 1
    logs_doc = pl.read_json(folder, f"logs/{pl.fs_name(checkout['id'])}.json")
    assert logs_doc and len(logs_doc["samples"]) <= 20
    assert "10.0." not in json.dumps(logs_doc["templates"])
    blob = json.dumps(v2)
    assert "Northwind" not in blob and "Contoso" not in blob and "cannot pay" not in blob
    assert "SUP-4103" not in json.dumps(checkout["tickets"])

    # The report endpoint serves v2 (html carries the root-cause chain).
    html = client.get(f"/v1/vigil/reports/{vrid}/html")
    assert html.status_code == 200 and "First failure" in html.text

    # Feedback: confirm the checkout cause -> the knowledge graph learns it, without numbers
    # or customer names; "not an anomaly" on another finding -> an exclusion for that series.
    fb = client.post(f"/v1/vigil/runs/{vrid}/feedback", json={
        "target": "problem", "id": checkout["id"], "verdict": "confirm"})
    assert fb.status_code == 200, fb.text
    learned = fb.json()["learning"]["text"]
    assert learned and not any(ch.isdigit() for ch in learned.replace("<n>", ""))
    with engine.begin() as c:
        causes = KnowledgeGraphService().known_causes(c, ops, "checkout-api")
        events = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND "
                                "event_type = 'vigil.feedback'"), {"p": ops}).scalar()
    assert any(k["name"] == learned for k in causes) and events == 1
    other = next(f for c in cards for f in c["findings"] if c["id"] != checkout["id"])
    na = client.post(f"/v1/vigil/runs/{vrid}/feedback", json={
        "target": "finding", "id": other["id"], "verdict": "not_anomaly",
        "reason": "maintenance", "every": "week"})
    assert na.status_code == 200, na.text
    own = client.get("/v1/vigil/settings").json()["org"]["settings"]
    excl = [o for o in own.get("series_overrides") or [] if o.get("exclude")]
    assert excl and excl[-1]["match"]["signal"] == other["signal"], own
    assert excl[-1]["exclude"][-1]["reason"] == "maintenance"
    assert na.json()["tuning"]["settings_version"] >= 2
    wrong = client.post(f"/v1/vigil/runs/{vrid}/feedback", json={
        "target": "finding", "id": other["id"], "verdict": "wrong_cause"})
    assert wrong.status_code == 422

    # On demand: investigate one problem again -> v3, and the report endpoint follows.
    inv = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/investigate")
    assert inv.status_code == 200, inv.text
    assert inv.json()["report_version"] == 3 and inv.json()["card"]["status"] == "proposed"
    js = client.get(f"/v1/vigil/reports/{vrid}/json").json()
    assert js["version"] == 3
    fix = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/fix", json={})
    assert fix.status_code == 422 and "project" in fix.text   # the demo skill names no project

    # Acceptance D-15: Investigate uses the root-cause engine and model set NOW, not the run's.
    # Acceptance D-10: an Investigate that finds no root cause makes no new report version.
    from boss_engine.vigil import agents

    real_run = agents.run_agent
    asked = []

    def recording(*a, **k):
        asked.append((k.get("role"), k.get("engine"), k.get("model")))
        return real_run(*a, **k)

    put = client.put("/v1/vigil/settings", json={"settings": {
        "root_cause": {"engine": "scripted", "model": "scripted-v1"}}})
    assert put.status_code == 200, put.text
    import pytest as _pt

    mp = _pt.MonkeyPatch()
    try:
        mp.setattr(agents, "run_agent", recording)
        again = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/investigate")
        assert again.status_code == 200, again.text
        assert ("root_cause", "scripted", "scripted-v1") in asked, asked
        assert again.json()["report_version"] == 4
        mp.setattr(agents, "run_agent", lambda *a, **k: agents.Answer(
            {}, "", "the agent run ended 'budget_wait'", "scripted", "scripted-v1", "arun_x",
            status="budget_wait", answered=False))
        empty = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/investigate")
        assert empty.status_code == 200, empty.text
        body = empty.json()
        assert body["report_version"] == 4 and body["card"]["status"] == "incomplete"
        assert "budget_wait" in body["card"]["summary"] and body["card"]["agent_run_id"] == "arun_x"
        assert client.get(f"/v1/vigil/reports/{vrid}/json").json()["version"] == 4
    finally:
        mp.undo()
