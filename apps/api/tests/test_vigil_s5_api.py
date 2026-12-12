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


def _work(eng) -> int:
    """Execute every queued agent.run job, as the worker does (agent_run_worker.execute), so
    the Vigil agents admitted on the worker run here. Returns how many ran."""
    from boss_engine.services import agent_run_worker
    from boss_engine.services.jobs import JobLeaseService

    jobs = JobLeaseService(get_settings())
    n = 0
    for _ in range(200):
        with eng.begin() as c:
            job = jobs.claim_job(c, "w_vigil_test", ["agent.run"], 120)
        if not job:
            return n
        result = agent_run_worker.execute(eng, get_settings(), kind=job["kind"], job_id=job["id"],
                                         run_id=job["payload"]["run_id"], worker_id="w_vigil_test",
                                         lease_token=job["lease_token"])
        if not result.get("job_deferred"):          # as the worker finishes its job
            with eng.begin() as c:
                jobs.complete(c, "w_vigil_test", job["id"], job["lease_token"], result)
        n += 1
    return n


def _drive(eng, project_id: str, run_id: str, budget_s: float = 3600, *,
           hold_agents: int = 0) -> str:
    """Tick the workflow; agent jobs are executed between ticks, except for the first
    ``hold_agents`` ticks that find agent runs waiting (a slow agent, outliving any lease)."""
    from boss_engine.services import workflow_capability_runner as runner

    t0 = time.monotonic()
    status = "running"
    held = 0
    while time.monotonic() - t0 < budget_s:
        with eng.begin() as c:
            c.execute(text("UPDATE workflow_step_runs SET run_after = now() - interval '1 second' "
                           "WHERE workflow_run_id = :r AND status IN ('ready', 'waiting', "
                           "'pending') AND run_after > now()"), {"r": run_id})
            runner.tick(c, _Ctx(eng), project_id=project_id)
            status = c.execute(text("SELECT status FROM workflow_runs WHERE id = :r"),
                               {"r": run_id}).scalar()
            queued = c.execute(text("SELECT count(*) FROM jobs WHERE kind = 'agent.run' AND "
                                    "status IN ('queued', 'ready', 'pending')")).scalar()
        if status not in ("running", "validating", "waiting"):
            return str(status)
        if queued and held < hold_agents:
            held += 1
            with eng.begin() as c:
                # NO LEASE IS HELD WHILE AGENTS RUN: the waiting Vigil step is not leased.
                leased = c.execute(text(
                    "SELECT step_id FROM workflow_step_runs WHERE workflow_run_id = :r AND "
                    "status IN ('leased', 'running')"), {"r": run_id}).scalars().all()
            assert not leased, leased
            continue
        _work(eng)
    return str(status)


def _setup(client, engine, ops):
    from boss_engine.vigil.demo import demo_dashboard, load_demo, regions_catalogue

    load_demo(engine, ops, end=END, weeks=5, regions=REGIONS, services=SERVICES)
    for name, tier in (("Highest traffic", 0), ("Newest regions", 2), ("EU", None)):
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
    # #549 re-test P-3: a VALID file is proposed as is: no agent reads or rewrites it.
    job = got.json()["job"]
    assert job["status"] == "proposed" and job["job_id"] is None, job
    proposal = got.json()["proposal"]
    assert proposal["status"] == "pending" and proposal["skill_key"] == "health_demo_fleet"
    assert proposal["review"]["by"] == "BOSS", proposal["review"]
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
        "region_selector": {"groups": ["Highest traffic", "Newest regions"]},
        "health_model": {"standard": True, "skills": [{"skill_key": "health_demo_fleet"}]}}})
    assert task.status_code == 201, task.text
    tid = task.json()["task"]["id"]
    started = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={"period": {"end": END}})
    assert started.status_code == 202, started.text
    wrun = started.json()["run"]["workflow_run_id"]
    status = _drive(engine, ops, wrun, hold_agents=6)
    with engine.begin() as c:
        steps = {r["step_id"]: dict(r) for r in c.execute(text(
            "SELECT step_id, status, last_error, output FROM workflow_step_runs "
            "WHERE workflow_run_id = :r AND iteration = 0"), {"r": wrun}).mappings()}
    if status != "completed":
        with engine.begin() as c:
            agents_seen = c.execute(text(
                "SELECT a.finalize_ctx->'agent_step'->>'vigil_key' AS k, a.status, "
                "(SELECT string_agg(j.status, ',') FROM jobs j WHERE j.payload->>'run_id' = a.id) "
                "FROM agent_runs a WHERE a.project_id = :p"), {"p": ops}).all()
    assert status == "completed", ({k: (v["status"], v["last_error"]) for k, v in steps.items()
                                    if v["status"] not in ("succeeded", "pending")},
                                   [tuple(r) for r in agents_seen])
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

    # N-1: every Vigil agent ran exactly once per key, however long it was held, and the
    # run's agent spend is the cumulative total of those runs.
    with engine.begin() as c:
        keys = c.execute(text(
            "SELECT finalize_ctx->'agent_step'->>'vigil_key' AS k, count(*) FROM agent_runs "
            "WHERE project_id = :p AND finalize_ctx->'agent_step'->>'vigil_key' LIKE :v "
            "GROUP BY 1"), {"p": ops, "v": f"{vrid}:%"}).all()
        counts = runs.row(c, vrid)["counts"]
    assert keys and all(n == 1 for _k, n in keys), keys
    assert any(":rc:" in k for k, _n in keys)
    assert float(counts.get("agent_tokens") or 0) > 0

    # On demand (N-2): Investigate answers 202 at once; the agent runs on the worker; the
    # attempt and the next report version appear when it ends.
    inv = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/investigate")
    assert inv.status_code == 202, inv.text
    arun = inv.json()["agent_run_id"]
    url = f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/root-cause?agent_run_id={arun}"
    assert client.get(url).json()["status"] == "running"
    # #549 review: a double click (or a second tab) gets the run already going, never a
    # second paid run.
    twice = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/investigate")
    assert twice.status_code == 202 and twice.json()["agent_run_id"] == arun, twice.text
    with engine.begin() as c:
        mine = c.execute(text(
            "SELECT count(*) FROM agent_runs WHERE project_id = :p AND "
            "starts_with(finalize_ctx->'agent_step'->>'vigil_key', :k)"),
            {"p": ops, "k": f"{vrid}:investigate:{checkout['id']}:"}).scalar()
        other = c.execute(text(
            "SELECT id FROM agent_runs WHERE project_id = :p AND "
            "starts_with(finalize_ctx->'agent_step'->>'vigil_key', :k) LIMIT 1"),
            {"p": ops, "k": f"{vrid}:val:"}).scalar()
    assert mine == 1
    # The poll accepts only this problem's own runs.
    if other:
        assert client.get(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/root-cause"
                          f"?agent_run_id={other}").status_code == 404
    # #549 review: the worker dies between the agent's settlement and its after-commit hook.
    # The poll finishes it (idempotently), so it never reads "running" forever.
    from boss_engine.services import agent_run_worker

    import pytest as _pt0

    lost = _pt0.MonkeyPatch()
    try:
        lost.setattr(agent_run_worker, "_after_commit", lambda *_a, **_k: None)
        _work(engine)
    finally:
        lost.undo()
    with engine.begin() as c:
        assert c.execute(text("SELECT status FROM agent_runs WHERE id = :i"),
                         {"i": arun}).scalar() == "completed"
    seen = client.get(url).json()
    assert seen["status"] == "done" and seen["attempt"]["status"] == "proposed", seen
    assert seen["report_version"] == 3
    again_seen = client.get(url).json()                    # idempotent: no second version
    assert again_seen["report_version"] == 3 and len(again_seen["attempts"]) == len(
        seen["attempts"])
    # #549 re-test D-07: the run's totals include the Investigate's spend (recomputed from the
    # agent runs, so nothing is counted twice).
    with engine.begin() as c:
        tot = runs.row(c, vrid)["counts"]
    assert int(tot.get("investigate_tokens") or 0) > 0, tot
    with engine.begin() as c:
        assert int(tot["report_version"]) == int(runs.row(c, vrid)["version"]) == 3, tot
    assert int(tot["agent_tokens"]) >= int(tot["investigate_tokens"]) + int(
        tot.get("root_cause_tokens") or 0), tot
    view = client.get(f"/v1/vigil/agent-runs/{arun}")
    assert view.status_code == 200 and view.json()["agent_run"]["status"] == "completed"
    js = client.get(f"/v1/vigil/reports/{vrid}/json").json()
    assert js["version"] == 3
    fix = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/fix", json={})
    assert fix.status_code == 422 and "project" in fix.text   # the demo skill names no project
    # Final acceptance M1: a project BOSS doesn't have is refused in words (it answered 200 with
    # code_task not_found, and the sheet said nothing).
    fix = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/fix",
                      json={"repo": "example-org/edge", "project": "no-such-project"})
    assert fix.status_code in (404, 422), fix.text
    assert fix.status_code != 200 and "no-such-project" in fix.text

    # D-15: Investigate uses the root-cause engine and model set NOW.
    # D-10 / N-3: an attempt that finds no root cause makes no new version, keeps the card the
    # report shows, and is the LATEST attempt, with its reason, after a final-answer turn.
    put = client.put("/v1/vigil/settings", json={"settings": {
        "root_cause": {"engine": "scripted", "model": "scripted-v1"}}})
    assert put.status_code == 200, put.text
    again = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/investigate")
    assert again.status_code == 202 and again.json()["model"] == "scripted-v1", again.text
    _work(engine)
    from boss_engine.vigil import scripted

    import pytest as _pt

    mp = _pt.MonkeyPatch()
    try:
        mp.setattr(scripted, "reply", lambda prompt: "I looked at the series but ran out.")
        empty = client.post(f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/investigate")
        assert empty.status_code == 202, empty.text
        assert _work(engine) == 2          # the run, then its final-answer turn
    finally:
        mp.undo()
    url = (f"/v1/vigil/runs/{vrid}/problems/{checkout['id']}/root-cause"
           f"?agent_run_id={empty.json()['agent_run_id']}")
    last = client.get(url).json()
    assert last["attempt"]["status"] == "incomplete", last
    assert "without the asked-for fields" in last["attempt"]["agent_reason"]
    assert last["attempts"][0]["agent_run_id"] == empty.json()["agent_run_id"]
    assert last["card"]["status"] == "proposed"                # the report's card stands
    assert client.get(f"/v1/vigil/reports/{vrid}/json").json()["version"] == 4
