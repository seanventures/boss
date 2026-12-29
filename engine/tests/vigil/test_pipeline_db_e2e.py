"""Operation Vigil end to end on the seeded demo fleet, through the real workflow runner and a
real database (runs under ~/boss-ops/testdb.sh).

The demo fleet is loaded into an Operations project's own metric floor (S3's ``load_demo``), read
back through the BOSS floor source (promql_lite). A task is made from the demo Grafana dashboard
(imported as its signal set) over the Highest traffic, Newest regions and All other regions regions, and a rerun of the
demo's final week is driven step by step through ``vigil_health_anomaly_report``: scope, a
for_each over the regions, fan-in, validation, render, publish, root cause, learn.

The report must:
- find what the demo injected (scored with the replay harness's rules, vigil.demo.score);
- not report the scrape gap as an anomaly (it is missing data: no finding, or one marked
  inconclusive or rejected);
- group the nginx-edge memory leak, rolled out to four regions over a day, into ONE problem;
- grade the fleet, every group and every region.

``VIGIL_E2E_FLEET=small`` (the default, and what CI runs) covers the leak's regions and the
scrape gap's on nginx-edge; ``full`` runs all 12 regions and 4 services (5 weeks, about 6 million
points: a heavy run, take ~/boss-ops/heavy.lock). Either way the driven run must finish within
RUN_BUDGET_S.
"""
from __future__ import annotations

import json
import os
import time
import uuid

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings
from boss_engine.vigil import pipeline as pl
from boss_engine.vigil.demo import fleet, plan
from boss_engine.vigil.demo.score import score_run

END = 1_765_411_200          # a Thursday 00:00 UTC, step-aligned (as test_demo_fleet)
#: CI runs the SMALL fleet (six regions, nginx-edge: the leak's four regions and the scrape gap's,
#: a couple of minutes). The full fleet (12 regions x 4 services, 6.3 M points) is opt-in.
FLEET = os.environ.get("VIGIL_E2E_FLEET", "small").strip().lower()
#: The driven run (after the load) must finish within this, full fleet included.
RUN_BUDGET_S = 600


@pytest.fixture()
def pg():
    from tests._obs_seed import pg_engine

    return pg_engine()


@pytest.fixture()
def vigil_store(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "vigil_store", "local")
    monkeypatch.setattr(get_settings(), "vigil_root", str(tmp_path / "vigil"))
    return tmp_path / "vigil"


@pytest.fixture()
def org(pg, monkeypatch):
    """A fresh org whose Vigil agents run on the scripted conformance engine: no test here ever
    calls a real model (vigil.engines.agent_engine refuses one under pytest). Step staffing's
    judgment, which may ask a model after a run starts, is off for the same reason."""
    from boss_engine.vigil import settings_store

    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    monkeypatch.setattr(get_settings(), "step_staffing_judgment_enabled", False, raising=False)
    oid = f"org_vigil_{uuid.uuid4().hex[:8]}"
    with pg.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'Vigil e2e')"), {"o": oid})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'Vigil e2e')"),
                  {"w": f"ws_{oid}", "o": oid})
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""},
                                        "root_cause": {"engine": "scripted", "model": ""}},
                               actor="e2e")
    yield oid


@pytest.fixture()
def model_calls(monkeypatch):
    """A COUNTING ENGINE: every model call a Vigil step starts (an agent run admitted for it, or
    a synchronous agent turn), recorded against the step running at the time. The calls go
    through to the scripted engine unchanged."""
    from boss_engine.vigil import agents, capabilities, jobs

    calls: list[tuple[str, str]] = []
    current = {"step": "outside a step"}
    run = capabilities.run

    def counted_run(key, *a, **k):
        before, current["step"] = current["step"], key.split(".", 1)[-1]
        try:
            return run(key, *a, **k)
        finally:
            current["step"] = before

    admit, run_agent = jobs.admit, agents.run_agent

    def counted_admit(*a, **k):
        calls.append((current["step"], str(k.get("key") or "")))
        return admit(*a, **k)

    def counted_agent(*a, **k):
        calls.append((current["step"], "sync:" + str(k.get("role") or "")))
        return run_agent(*a, **k)

    monkeypatch.setattr(capabilities, "run", counted_run)
    monkeypatch.setattr(jobs, "admit", counted_admit)
    monkeypatch.setattr(agents, "run_agent", counted_agent)
    return calls


def _grafana_mcp_over_the_floor(floor_project: str, monkeypatch, sources_config, mcp_id: str,
                                server: dict):
    """A FAKE GRAFANA MCP SERVER: the mcp source ``mcp_id`` reads through the real governed
    source and the real ``grafana_mcp`` profile (request building, chunking, dims, response
    mapping), and its ``query_prometheus`` tool answers from the demo floor's PromQL engine in
    Grafana's own answer shape ({data: [{metric, values: [[ts, "v"]]}]}).

    EVERY READ GOES THROUGH THE REAL MONEY PATH (v1.5.3 regression): ``_invoke_mcp_skill`` with
    ``transient_read`` on the collect step's OWN open transaction — the budget reservation, the
    receipt, the call and the settlement — and only the MCP server's HTTP answer is faked. The
    e2e used to replace the whole read, so "cost reconciliation failed: Receipt not found" on
    every governed read passed the gate."""
    import json as _json
    from datetime import datetime

    from boss_engine.services import agent_loop, mcp_client
    from boss_engine.services import promql_lite as pq
    from boss_engine.vigil.sources.base import RateLimiter
    from boss_engine.vigil.sources.floor import BossFloorSource, evaluate_range
    from boss_engine.vigil.sources.governed_mcp import GovernedSource
    from boss_engine.vigil.sources.grafana_mcp import GrafanaMcpProfile
    from boss_engine.vigil.sources.mcp import McpMetricSource, unwrap_tool_output

    calls = []
    floor = {}

    def answer(args):
        assert args["datasourceUid"] == "vm"
        assert args["queryType"] == "range" and isinstance(args["stepSeconds"], int)
        ts = lambda v: int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp())  # noqa: E731
        node = pq.parse(args["expr"])
        lo, hi = ts(args["startTime"]), ts(args["endTime"])
        got = evaluate_range(node, floor["src"]._store(node, lo, hi), lo, hi, args["stepSeconds"])
        return {"data": [{"metric": labels, "values": [[t, repr(float(v))] for t, v in pts]}
                         for labels, pts in got.values()]}

    def call_tool(self, url, tool, args, headers=None, **kw):     # the server's HTTP answer
        assert tool == "query_prometheus"
        return {"content": [{"type": "text", "text": _json.dumps(answer(args))}]}

    monkeypatch.setattr(mcp_client.MCPClient, "call_tool", call_tool)

    class FakeGrafanaMcp(GovernedSource):
        def __init__(self, connect, connection):
            McpMetricSource.__init__(self, connection, get_settings(), floor_project, server,
                                     "query_prometheus", tenant_scope=("", floor_project))
            self.profile = GrafanaMcpProfile({"datasource_uid": "vm"},
                                             scrape_interval_s=fleet.STEP_S)
            self.dashboard_tool, self.workflow_run = "get_dashboard_by_uid", None
            self._limiter = RateLimiter(1e6)
            floor["src"] = BossFloorSource(connect, floor_project, scrape_interval_s=fleet.STEP_S)

        def _read(self, tool, args):
            calls.append(tool)
            outcome = agent_loop._invoke_mcp_skill(
                self.connection, get_settings(), floor_project, server, {"name": tool}, args,
                run_id="wfr_e2e", step=0, actor="e2e", transient_read=True)
            assert outcome.get("status") == "succeeded", (outcome.get("reason"),
                                                          outcome.get("result"))
            return unwrap_tool_output((outcome.get("result") or {}).get("output"))

    real = sources_config.build

    def build(connection, app_settings, org_id, source_id, **kw):
        if source_id == mcp_id:
            return FakeGrafanaMcp(kw.get("connect") or (lambda: connection.engine.begin()),
                                  connection)
        return real(connection, app_settings, org_id, source_id, **kw)

    monkeypatch.setattr(sources_config, "build", build)
    return calls


def _fleet():
    if FLEET == "small":
        return (("na-east-1", "eu-west-1", "ap-south-1", "sa-east-1", "na-west-1",
                 "eu-central-1"), ("nginx-edge",))
    return None, None


def _drive(eng, project_id: str, run_id: str, *, budget_s: float = 3600) -> str:
    from boss_engine.services import workflow_capability_runner as runner

    from ..test_workflow_capability_runner import Ctx

    t0 = time.monotonic()
    status = "running"
    while time.monotonic() - t0 < budget_s:
        with eng.begin() as c:
            c.execute(text("UPDATE workflow_step_runs SET run_after = now() - interval '1 second' "
                           "WHERE workflow_run_id = :r AND status IN ('ready', 'waiting', "
                           "'pending') AND run_after > now()"), {"r": run_id})
            runner.tick(c, Ctx(eng), project_id=project_id)
            status = c.execute(text("SELECT status FROM workflow_runs WHERE id = :r"),
                               {"r": run_id}).scalar()
        if status not in ("running", "validating", "waiting"):
            return str(status)
        _work(eng)
    return str(status)


def _work(eng) -> None:
    """Vigil's agents run on the worker (vigil/jobs.py): execute their queued agent.run jobs
    here, as the worker would."""
    from boss_engine.services import agent_run_worker
    from boss_engine.services.jobs import JobLeaseService

    jobs = JobLeaseService(get_settings())
    for _ in range(100):
        with eng.begin() as c:
            job = jobs.claim_job(c, "w_vigil_e2e", ["agent.run"], 120)
        if not job:
            return
        result = agent_run_worker.execute(eng, get_settings(), kind=job["kind"], job_id=job["id"],
                                         run_id=job["payload"]["run_id"], worker_id="w_vigil_e2e",
                                         lease_token=job["lease_token"])
        if not result.get("job_deferred"):          # as the worker finishes its job
            with eng.begin() as c:
                jobs.complete(c, "w_vigil_e2e", job["id"], job["lease_token"], result)


@pytest.mark.parametrize("via", ["floor", "grafana_mcp", "multi_set"])
def test_a_task_over_the_demo_fleet_runs_end_to_end(pg, org, vigil_store, model_calls, via,
                                                     monkeypatch):
    from boss_engine.vigil import operations, regions, runs, sources_config, tasks
    from boss_engine.vigil.demo import demo_dashboard, load_demo, regions_catalogue
    from boss_engine.vigil.demo.health_model import demo_health_model, demo_task_settings
    from boss_engine.vigil.store import RunFolder, read_manifest

    settings = get_settings()
    regs, svcs = _fleet()
    with pg.begin() as c:
        ops = operations.ensure(c, settings, org, actor="e2e")["project_id"]
    t0 = time.monotonic()
    manifest = load_demo(pg, ops, end=END, weeks=5, regions=regs, services=svcs)
    loaded_s = time.monotonic() - t0
    p = plan(END, regions=regs, services=svcs)
    with pg.begin() as c:
        for name, tier in (("Highest traffic", 0), ("Newest regions", 2), ("All other regions", 1), ("EU", None)):
            regions.create_group(c, org, {"name": name, "tier": tier})
        for r in regions_catalogue():
            if r["key"] in p.regions:
                regions.create_region(c, org, {k: r[k] for k in ("key", "display_name", "tier",
                                                                 "traffic_weight", "groups")})
        src = sources_config.create(c, org, {"name": "Demo floor", "kind": "boss_floor",
                                             "config": {"project_id": ops,
                                                        "scrape_interval_s": fleet.STEP_S}},
                                    actor="e2e")
        mcp = None
        if via == "grafana_mcp":
            # The same demo data, read through Grafana's MCP server's tools (a fake server).
            mcp = sources_config.create(c, org, {"name": "Grafana MCP", "kind": "mcp", "config": {
                "server_id": "grafana", "profile": "grafana_mcp",
                "profile_options": {"datasource_uid": "vm"}}}, actor="e2e")
            assert mcp["config"]["query_tool"] == "query_prometheus"
            from boss_engine.services import mcp_registry

            registered = mcp_registry.register_mcp_server(
                c, ops, "grafana-e2e", "https://grafana.example.com/mcp", actor="e2e",
                risk_tier=0, provenance={"trusted": True},
                tool_risk_overrides={"query_prometheus": 0})
            mcp_calls = _grafana_mcp_over_the_floor(ops, monkeypatch, sources_config, mcp["id"],
                                                    registered)
        sset = tasks.import_signal_set(c, settings, org, actor="e2e", dashboard=demo_dashboard(),
                                       name="Demo fleet")
        sets = {"signal_set_id": sset["id"]}
        if via == "multi_set":
            # A SECOND DASHBOARD in the same task ("Hosts"): its panels chart the same queries
            # (each read once) under its own name, so the report has a section per dashboard
            # and the scores stay those of the single dashboard.
            hosts = dict(demo_dashboard(), uid="vigil-demo-hosts", title="Hosts")
            hosts["panels"] = [dict(pp, id=900 + i, title=f"Hosts · {pp.get('title')}")
                               for i, pp in enumerate(demo_dashboard().get("panels") or [])][:3]
            hset = tasks.import_signal_set(c, settings, org, actor="e2e", dashboard=hosts,
                                           name="Hosts")
            sets = {"signal_set_ids": [sset["id"], hset["id"]]}
        task = tasks.create_task(c, settings, org, {
            "name": "Weekly fleet health", **sets,
            "source_id": mcp["id"] if via == "grafana_mcp" else src["id"],
            "region_selector": {"groups": ["Highest traffic", "Newest regions", "All other regions"]},
            "health_model": {"standard": True, "skills": [demo_health_model()]},
            "settings": demo_task_settings(),
            "schedule": {"cadence": "weekly", "weekday": 0, "hour": 6, "minute": 0}},
            actor="e2e")
        assert task["schedule"] and task["schedule"]["enabled"], task
        started = tasks.start(c, settings, org, task["id"], actor="e2e", trigger="rerun",
                              period={"end": END})
        again = tasks.start(c, settings, org, task["id"], actor="e2e", trigger="rerun",
                            period={"end": END})
        assert again["duplicate"] and again["workflow_run_id"] == started["workflow_run_id"]
    t1 = time.monotonic()
    status = _drive(pg, ops, started["workflow_run_id"], budget_s=RUN_BUDGET_S)
    run_s = time.monotonic() - t1
    assert run_s < RUN_BUDGET_S, f"the run took {run_s:.0f}s (budget {RUN_BUDGET_S}s)"
    with pg.begin() as c:
        steps = {r["step_id"]: dict(r) for r in c.execute(text(
            "SELECT step_id, status, last_error, output FROM workflow_step_runs "
            "WHERE workflow_run_id = :r AND iteration = 0"),
            {"r": started["workflow_run_id"]}).mappings()}
        assert status == "completed", (status, {k: (v["status"], v["last_error"])
                                                for k, v in steps.items()})
        vrid = steps["scope"]["output"]["vigil_run_id"]
        # Step rows hold ids and counts only: no region key or name, no grade (#542 review).
        scoped = json.dumps(steps["scope"]["output"])
        collects = [json.dumps(r[0]) for r in c.execute(text(
            "SELECT output FROM workflow_step_runs WHERE workflow_run_id = :r "
            "AND step_id = 'collect_region'"), {"r": started["workflow_run_id"]}).all()]
        for region in p.regions:
            assert f'"{region}"' not in scoped and all(f'"{region}"' not in x for x in collects)
        assert "grade" not in json.dumps({k: v["output"] for k, v in steps.items()})
        row = runs.row(c, vrid)
        listed = tasks.reports(c, org, task["id"])
    # v1 is the report; when the root-cause agent investigated a critical problem (S5) the
    # period's report is re-rendered with the root causes as v2.
    rc = steps["root_cause"]["output"]
    want = 2 if rc.get("investigated") else 1
    assert row["status"] == "complete" and row["version"] == want, (row, rc)
    assert not any("grade" in k or "score" in k for k in row["counts"]), row["counts"]
    assert listed and listed[0]["files"]["html"] == f"report/v{want}.html"
    store, prefix = runs.folder_of(settings, row)
    folder = RunFolder(store, prefix, run_id=vrid, org_id=org, task_id=task["id"],
                       period=prefix.split("/")[2], created_at=row["created_at"],
                       expires_at=row["expires_at"])
    man = read_manifest(store, prefix)
    paths = {f["path"] for f in man.files}
    assert {"scope.json", "findings.jsonl", "problems.json", "health.json", "validation.jsonl",
            "report/v1.json", "report/v1.html", "report/v1.md", "report/v1.confluence.xml"} <= paths
    doc = pl.read_json(folder, "report/v1.json")
    findings = pl.read_jsonl(folder, "findings.jsonl")
    verdicts = {v["finding_id"]: v for v in pl.read_jsonl(folder, "validation.jsonl")}
    labels = [lab.as_dict() for lab in p.labels]
    secondary = [lab.as_dict() for lab in fleet.secondary_labels(p.labels)]
    problems = (pl.read_json(folder, "problems.json") or {}).get("problems") or []
    score = score_run(findings, verdicts, labels, secondary=secondary, problems=problems)
    out = {"fleet": FLEET, "regions": len(p.regions), "services": len(p.services),
           "points": manifest["points"], "load_s": round(loaded_s, 1), "run_s": round(run_s, 1),
           "findings": len(findings), "score": score,
           "regions_graded": {r["region"]: r["grade"] for r in doc["regions"]},
           "fleet_grade": doc["fleet"]["grade"],
           "groups": {g["name"]: g["grade"] for g in doc["groups"]},
           "problems": {k: len(doc["problems"][k]) for k in ("new", "ongoing", "recurring")},
           "counts": row["counts"]}
    report_path = os.environ.get("VIGIL_E2E_REPORT")
    if report_path:
        with open(report_path, "w") as fh:
            json.dump(out, fh, indent=2, default=str)
        with open(report_path.replace(".json", ".html"), "wb") as fh:
            fh.write(store.read(prefix + "/report/v1.html"))

    # Every injected incident that should be found is found.
    for lab in score["labels"]:
        if lab["expected"] == "detect":
            assert lab["findings"], f"{lab['id']} was not found"
    # The scrape gap is not reported: no finding there, or only rejected/inconclusive ones.
    gap = next(lab for lab in score["labels"] if lab["type"] == "scrape_gap")
    assert all(f["verdict"] in ("rejected", "inconclusive") for f in gap["findings"]), gap
    # The nginx-edge leak, rolled out over a day, is ONE problem across its regions.
    leak_regions = {lab["region"] for lab in labels if lab["type"] == "memory_leak"}
    leak_ids = {f["id"] for lab in score["labels"] if lab["type"] == "memory_leak"
                for f in lab["findings"]}
    cards = [c for k in ("new", "ongoing", "recurring") for c in doc["problems"][k]]
    holding = [c for c in cards if leak_ids & {f["id"] for f in c["findings"]}]
    assert len(holding) == 1, [c["title"] for c in holding]
    assert leak_regions <= set(holding[0]["regions"]), holding[0]["regions"]
    # Health is graded for the fleet, every group and every region.
    grades = ("Healthy", "Watch", "At risk", "Unhealthy", "Unknown")
    assert doc["fleet"]["grade"] in grades
    assert {g["name"] for g in doc["groups"]} >= {"Highest traffic"}
    assert all(r["grade"] in grades for r in doc["regions"])
    assert len(doc["regions"]) == len(p.regions)
    assert doc["heatmap"]["days"] and len(doc["heatmap"]["rows"]) == len(p.regions)
    assert "kept until" in doc["appendix"]["retention"]
    # Each group shows its OWN saved tier, even where groups overlap (acceptance D-06).
    saved = {"Highest traffic": 0, "Newest regions": 2, "All other regions": 1}
    for g in doc["groups"]:
        if g["name"] in saved:
            assert g["tier"] == saved[g["name"]], (g["name"], g["tier"])
    # Every problem says each validation check once, with its real result (D-12).
    for c in cards:
        names = [v["check"] for v in c["validation"]]
        assert len(names) == len(set(names)) and names, c["validation"]
        assert all(v["result"] in ("agree", "disagree", "skipped") for v in c["validation"])
    assert any(v["result"] == "agree" for c in cards for v in c["validation"])

    with pg.begin() as c:
        view = tasks.pipeline_view(c, org, task["id"], started["workflow_run_id"],
                                   app_settings=settings)
        # The run measured each region's traffic and refreshed its weight (D-05).
        scope = pl.read_json(folder, "scope.json")
        measured = pl.region_traffic(folder, scope, scope["regions"])
        weights = {r["key"]: r["traffic_weight"]
                   for r in regions.list_regions(c, org, may_see_restricted=True)}
        # Lifecycle compares with an EARLIER period, never a rerun of this one (D-16).
        same = {**scope, "period": dict(scope["period"])}
        later = {**scope, "period": {"start": scope["period"]["end"],
                                     "end": scope["period"]["end"] + 7 * 86400}}
        assert tasks.previous_problems(c, settings, same) == []
        assert len(tasks.previous_problems(c, settings, later)) == len(problems)
    # ...as its SHARE of the fleet (3 decimals), never the absolute rate (the data rule).
    total = sum(measured.values())
    assert measured and all(weights[k] == pytest.approx(v / total, abs=0.0011)
                            for k, v in measured.items()), (measured, weights)
    assert all(0 <= w <= 1 for w in weights.values()) and \
        sum(weights.values()) == pytest.approx(1.0, abs=0.01)
    # The run view: collect's progress counts every finished region, its time is wall time,
    # and model spend is the steps' own (D-07, D-08).
    by_step = {s["step_id"]: s for s in view["steps"]}
    collect = by_step["collect_region"]
    assert collect["regions_done"] == collect["regions_total"] == len(p.regions), collect
    # Wall time is first start to last finish, and busy time is the regions' summed time, each
    # checked against the step rows themselves. `duration_s <= busy_s + 1` was NOT a property:
    # this driver runs the regions one tick at a time with agent jobs in between, so wall time
    # is busy time plus the driver's gaps, which grow on a loaded host (40.8 s vs 37.8 s,
    # 2026-12-29). Only the side-by-side workers make wall < busy, and the test has none.
    with pg.begin() as c:
        span = c.execute(text(
            "SELECT min(started_at), max(completed_at), "
            "sum(EXTRACT(EPOCH FROM completed_at - started_at)) FROM workflow_step_runs "
            "WHERE workflow_run_id = :r AND step_id = 'collect_region'"),
            {"r": started["workflow_run_id"]}).one()
    assert collect["duration_s"] == pytest.approx((span[1] - span[0]).total_seconds(), abs=0.01)
    assert collect["busy_s"] == pytest.approx(float(span[2]), abs=0.05)
    longest = max((lane["seconds"] or 0 for lane in view["lanes"]), default=0)
    assert longest - 0.01 <= collect["duration_s"] <= run_s + 1, (collect["duration_s"], run_s)
    # A step's spend is the run's per-step cost (every attempt), the weekly review's in render.
    vc = view["counts"]
    for sid in ("validate", "render", "root_cause"):
        assert by_step[sid]["tokens"] == int(vc.get(f"step_{sid}_tokens_in", 0)) + int(
            vc.get(f"step_{sid}_tokens_out", 0)), (sid, by_step[sid])
    assert view["totals"]["tokens"] == sum(s["tokens"] for s in view["steps"])
    print(json.dumps({k: v for k, v in out.items() if k != "score"}, default=str))
    print(json.dumps(score["overall"]), json.dumps(score["per_type"]))
    print(json.dumps({k: v for k, v in score["problems"].items() if k != "false_problems"}))
    # Every injected incident is in a reported problem, and nine in ten problems are real.
    assert score["problems"]["recall"] == 1.0, score["problems"]["missed"]
    assert score["problems"]["precision"] >= 0.9, score["problems"]["false_problems"]

    if via == "grafana_mcp":
        assert mcp_calls.count("query_prometheus") >= len(p.regions), len(mcp_calls)
    if via == "multi_set":
        sc = pl.read_json(folder, "scope.json")
        assert [x["name"] for x in sc["signal_sets"]] == ["Demo fleet", "Hosts"]
        assert len(sc["signals"]) == len(sset["signals"])           # each query read once
        final_doc = pl.read_json(folder, f"report/v{int(row['version'])}.json")
        assert [x["name"] for x in final_doc["signal_set_sections"]] == ["Demo fleet", "Hosts"]
        assert task["definition"]["signal_set_ids"] == [sset["id"], hset["id"]]
    # TOKENS ONLY WHERE JUDGMENT IS NEEDED (operator, hard rule). Statistics steps call no
    # model; validate only for findings its deterministic checks left undecided; render only
    # for the weekly review; root cause may.
    from boss_engine.vigil import verify as vf

    by: dict[str, list[str]] = {}
    for step_name, key in model_calls:
        by.setdefault(step_name, []).append(key)
    print(json.dumps({k: len(v) for k, v in by.items()}))
    for step_name in ("scope", "collect_region", "fan_in", "impact", "publish", "learn"):
        assert step_name not in by, (step_name, by.get(step_name))
    assert set(by) <= {"validate", "render", "root_cause"}, by
    checked = [vf.Verdict.from_dict(v) for v in pl.read_jsonl(folder, "validation.checks.jsonl")]
    undecided = {v.finding_id for v in vf.disagreements(checked)}
    for key in by.get("validate", []):
        assert ":val:" in key and key.split(":val:")[1].split(":")[0] in undecided, key
    assert all(":weekly:" in k for k in by.get("render", [])), by.get("render")
    assert len({k.split(":r")[0] for k in by.get("render", [])}) <= 1
    assert all(":rc:" in k for k in by.get("root_cause", [])), by.get("root_cause")
    # The per-step cost is in the run JSON and the report appendix (every step, zero or not).
    with pg.begin() as c:
        counts = runs.row(c, vrid)["counts"]
    assert all(isinstance(v, (int, float)) for v in counts.values())   # numbers only
    step_costs = runs.step_costs_of(counts)
    assert set(step_costs) >= {"scope", "collect_region", "fan_in", "validate", "impact",
                               "render", "publish", "root_cause", "learn", "investigate"}
    for step_name in ("scope", "collect_region", "fan_in", "impact", "publish", "learn"):
        assert step_costs[step_name] == {"calls": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0.0}
    final = pl.read_json(folder, f"report/v{int(row['version'])}.json")
    table = {r["step"]: r for r in final["appendix"]["step_costs"]}
    assert table["fan_in"]["note"] == "statistics only" and table["fan_in"]["calls"] == 0
    assert "Cost by step" in store.read(prefix + f"/report/v{int(row['version'])}.html").decode()

    # A DRY RUN (a preview, analyze_previews off) MAKES NO MODEL CALL AT ALL.
    model_calls.clear()
    with pg.begin() as c:
        dry = tasks.start(c, settings, org, task["id"], actor="e2e", trigger="dry_run")
    assert _drive(pg, ops, dry["workflow_run_id"], budget_s=RUN_BUDGET_S) == "completed"
    assert model_calls == [], model_calls



def test_the_grafana_mcp_e2e_reads_through_the_profile(pg, org, vigil_store, monkeypatch):
    """The fake server is really asked (a pass that never reached it would prove nothing)."""
    from boss_engine.vigil import sources_config
    from boss_engine.vigil.sources.base import SignalQuery

    from boss_engine.services import mcp_registry
    from boss_engine.vigil import operations

    with pg.begin() as c:
        ops = operations.ensure(c, get_settings(), org, actor="e2e")["project_id"]
        server = mcp_registry.register_mcp_server(
            c, ops, "grafana-profile", "https://grafana.example.com/mcp", actor="e2e",
            risk_tier=0, provenance={"trusted": True}, tool_risk_overrides={"query_prometheus": 0})
    calls = _grafana_mcp_over_the_floor(ops, monkeypatch, sources_config, "vs_fake", server)
    # Read inside one OPEN transaction, as a collect step does: the money path must settle.
    with pg.begin() as c:
        src = sources_config.build(c, None, org, "vs_fake")
        got = src.query_range(SignalQuery(id="s", query="count(up)"), END - 3600, END, 300)
        again = src.query_range(SignalQuery(id="s", query="count(up)"), END - 7200, END, 300)
    assert calls == ["query_prometheus", "query_prometheus"]
    assert isinstance(got, list) and isinstance(again, list)
