"""Operation Vigil S4 through the HTTP surface (BOSSAPP-1676): metric sources and the source
allowlist, signal sets from a Grafana dashboard (import, list, re-import diff), tasks (create,
version, restore, pause/resume, schedule), starting runs (run now, idempotent rerun of a period,
dry run), runs and reports, and the engines the agents may use. The end-to-end run itself is
engine/tests/vigil/test_pipeline_db_e2e.py."""
from __future__ import annotations

import copy

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings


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


@pytest.fixture(autouse=True)
def _no_model(monkeypatch):
    """Starting a run here never reaches a model: step staffing's judgment is off and Vigil's
    agents are the scripted conformance engine's."""
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    monkeypatch.setattr(get_settings(), "step_staffing_judgment_enabled", False, raising=False)


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "vigil_store", "local")
    monkeypatch.setattr(get_settings(), "vigil_root", str(tmp_path / "vigil"))


def _setup(client):
    from boss_engine.vigil.demo import demo_dashboard

    ops = client.post("/v1/vigil/operations-project").json()["project"]["project_id"]
    for name, tier in (("Highest traffic", 0), ("Newest regions", 2)):
        assert client.post("/v1/vigil/groups", json={"name": name, "tier": tier}).status_code == 201
    for key, tier, groups in (("na-east-1", 0, ["Highest traffic"]), ("eu-west-1", 0, ["Highest traffic"]),
                              ("sa-east-1", 2, ["Newest regions"])):
        assert client.post("/v1/vigil/regions", json={"key": key, "tier": tier,
                                                      "groups": groups}).status_code == 201
    src = client.post("/v1/vigil/sources", json={"name": "Floor", "kind": "boss_floor",
                                                 "config": {"project_id": ops}})
    assert src.status_code == 201, src.text
    sset = client.post("/v1/vigil/signal-sets/import", json={"dashboard": demo_dashboard(),
                                                             "name": "Demo"})
    assert sset.status_code == 201, sset.text
    return ops, src.json()["source"], sset.json()["signal_set"]


def test_sources_are_allowlisted_and_never_hold_a_credential(client, org, monkeypatch):
    import socket

    from boss_engine.vigil.sources import base

    # A stubbed resolver: the test never depends on real DNS (any machine, CI).
    table = {"prom.example.com": "93.184.216.34", "a": "93.184.216.35"}
    monkeypatch.setattr(base, "_resolve", lambda host, *_a: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], 0))] if host in table
        else (_ for _ in ()).throw(socket.gaierror("no such host")))
    monkeypatch.delenv("BOSS_CREDENTIAL_HOSTS", raising=False)
    monkeypatch.delenv(base.PRIVATE_SOURCES_VAR, raising=False)
    refused = client.post("/v1/vigil/sources", json={
        "name": "Prom", "kind": "prometheus", "config": {"base_url": "https://prom.example.com"}})
    assert refused.status_code == 422 and "allowlist" in refused.text
    # Allowed by the org, the same host is accepted (it resolves to a public address).
    assert client.put("/v1/vigil/settings", json={"settings": {
        "sources": {"allowed_hosts": ["prom.example.com"]}}}).status_code == 200
    ok = client.post("/v1/vigil/sources", json={
        "name": "Prom", "kind": "prometheus", "config": {"base_url": "https://prom.example.com"}})
    assert ok.status_code == 201, ok.text
    assert "secret" not in ok.json()["source"]["config"] and not ok.json()["source"]["has_secret"]
    meta = client.post("/v1/vigil/sources", json={
        "name": "Meta", "kind": "prometheus", "config": {"base_url": "http://169.254.169.254"}})
    assert meta.status_code == 422
    other_org = client.post("/v1/vigil/sources", json={
        "name": "Floor", "kind": "boss_floor", "config": {"project_id": "no-such-project"}})
    assert other_org.status_code == 404
    junk = client.post("/v1/vigil/sources", json={
        "name": "X", "kind": "prometheus", "config": {"base_url": "https://a", "password": "x"}})
    assert junk.status_code == 422 and "unknown config" in junk.text


def test_a_signal_set_imports_and_reimports_as_a_diff(client, org, store):
    from boss_engine.vigil.demo import demo_dashboard

    _ops, _src, sset = _setup(client)
    assert sset["signal_count"] == 7 and sset["region_variable"] == "region"
    listed = client.get("/v1/vigil/signal-sets").json()["signal_sets"]
    assert [s["id"] for s in listed] == [sset["id"]] and "signals" not in listed[0]
    dash = copy.deepcopy(demo_dashboard())
    gone = next(p for p in dash["panels"] if p.get("title") == "Memory working set")
    dash["panels"].remove(gone)
    diff = client.post(f"/v1/vigil/signal-sets/{sset['id']}/reimport",
                       json={"dashboard": dash}).json()["diff"]
    assert [s["id"] for s in diff["removed"]] == ["memory-working-set"] and not diff["applied"]
    applied = client.post(f"/v1/vigil/signal-sets/{sset['id']}/reimport",
                          json={"dashboard": dash, "apply": True}).json()["diff"]
    assert applied["applied"] and applied["version"] == 2
    assert client.get(f"/v1/vigil/signal-sets/{sset['id']}").json()["signal_set"][
        "signal_count"] == 6
    # A person corrects what the import guessed: kind, direction, plane.
    url = f"/v1/vigil/signal-sets/{sset['id']}/signals/control-plane-request-rate"
    fixed = client.patch(url, json={"kind": "business", "direction": "both", "plane": None})
    assert fixed.status_code == 200, fixed.text
    got = fixed.json()["signal_set"]
    sig = next(s for s in got["signals"] if s["id"] == "control-plane-request-rate")
    assert (sig["kind"], sig["direction"], sig["plane"]) == ("business", "both", None)
    assert got["version"] == 3 and sig["edited_by"]
    assert client.patch(url, json={"kind": "magic"}).status_code == 422
    assert client.patch(url, json={"query": "up"}).status_code == 422
    assert client.patch(f"/v1/vigil/signal-sets/{sset['id']}/signals/nope",
                        json={"kind": "other"}).status_code == 404


def test_a_task_over_the_demo_fleet_is_graded_against_the_demo_objectives(client, org, store):
    _ops, src, sset = _setup(client)
    task = client.post("/v1/vigil/tasks", json={"definition": {
        "name": "Demo", "signal_set_id": sset["id"], "source_id": src["id"],
        "region_selector": {"all": True}}}).json()["task"]
    d = task["definition"]
    assert d["health_model"]["skills"][0]["name"] == "vigil-demo-fleet"
    assert d["settings"]["health"]["availability_target"] == 0.995


def test_tasks_are_versioned_scheduled_paused_and_restored(client, org, store):
    _ops, src, sset = _setup(client)
    definition = {"name": "Weekly health", "signal_set_id": sset["id"], "source_id": src["id"],
                  "region_selector": {"groups": ["Highest traffic"]},
                  "schedule": {"cadence": "weekly", "weekday": 0, "hour": 6, "minute": 0}}
    bad = client.post("/v1/vigil/tasks", json={"definition": {**definition,
                                                              "retention_days": 120}})
    assert bad.status_code == 422 and "retention_days" in bad.text
    nothing = client.post("/v1/vigil/tasks", json={"definition": {
        **definition, "region_selector": {"groups": ["Nope"]}}})
    assert nothing.status_code == 422
    made = client.post("/v1/vigil/tasks", json={"definition": definition})
    assert made.status_code == 201, made.text
    task = made.json()["task"]
    assert task["version"] == 1 and task["schedule"]["enabled"]
    assert task["definition"]["retention_days"] == 21
    assert task["definition"]["approval"] == {"publish": "auto"}
    tid = task["id"]
    stale = client.put(f"/v1/vigil/tasks/{tid}", json={"definition": definition,
                                                       "expected_version": 0})
    assert stale.status_code == 409
    v2 = client.put(f"/v1/vigil/tasks/{tid}", json={"definition": {
        **definition, "name": "Weekly health (all)", "region_selector": {"all": True},
        "outputs": {"confluence": {"space": "OPS"}}, "approval": {"publish": "person"}},
        "expected_version": 1})
    assert v2.status_code == 200, v2.text
    assert v2.json()["task"]["version"] == 2 and v2.json()["task"]["name"] == "Weekly health (all)"
    versions = client.get(f"/v1/vigil/tasks/{tid}/versions").json()["versions"]
    assert [v["version"] for v in versions] == [2, 1]
    back = client.post(f"/v1/vigil/tasks/{tid}/versions/1/restore").json()["task"]
    assert back["version"] == 3 and back["definition"]["region_selector"] == {"groups": ["Highest traffic"]}
    paused = client.post(f"/v1/vigil/tasks/{tid}/pause").json()["task"]
    assert paused["status"] == "paused" and not paused["schedule"]["enabled"]
    resumed = client.post(f"/v1/vigil/tasks/{tid}/resume").json()["task"]
    assert resumed["status"] == "active" and resumed["schedule"]["enabled"]
    assert [t["id"] for t in client.get("/v1/vigil/tasks").json()["tasks"]] == [tid]


def test_runs_start_rerun_is_idempotent_and_a_dry_run_is_flagged(client, org, store):
    _ops, src, sset = _setup(client)
    tid = client.post("/v1/vigil/tasks", json={"definition": {
        "name": "Weekly", "signal_set_id": sset["id"], "source_id": src["id"],
        "region_selector": {"all": True}}}).json()["task"]["id"]
    period = {"end": "2025-12-11T00:00:00Z"}
    first = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={"period": period})
    assert first.status_code == 202, first.text
    again = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={"period": period}).json()["run"]
    assert again["duplicate"] and again["workflow_run_id"] == first.json()["run"]["workflow_run_id"]
    no_period = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={})
    assert no_period.status_code == 422
    dry = client.post(f"/v1/vigil/tasks/{tid}/dry-run", json={"sample": 2}).json()["run"]
    assert dry["trigger"] == "dry_run"
    now = client.post(f"/v1/vigil/tasks/{tid}/run", json={}).json()["run"]
    assert now["trigger"] == "run_now" and not now["duplicate"]
    runs = client.get(f"/v1/vigil/tasks/{tid}/runs").json()["runs"]
    assert sorted(r["trigger"] for r in runs) == ["dry_run", "rerun", "run_now"]
    assert [r for r in runs if r["dry_run"]][0]["trigger"] == "dry_run"
    assert client.get(f"/v1/vigil/tasks/{tid}/reports").json()["reports"] == []
    # The run view's data, before any step ran: steps and their timings, lanes once scoped.
    view = client.get(f"/v1/vigil/tasks/{tid}/runs/{now['workflow_run_id']}/pipeline")
    assert view.status_code == 200, view.text
    pv = view.json()["pipeline"]
    assert pv["trigger"] == "run_now"
    assert pv["totals"]["tokens"] == 0 and pv["totals"]["cost_usd"] == 0.0
    assert all({"duration_s", "tokens", "cost_usd", "status"} <= set(s) for s in pv["steps"])
    assert client.get(f"/v1/vigil/tasks/{tid}/runs/wfr_nope/pipeline").status_code == 404
    # STATUS AT READ TIME: the workflow ended, so the run reads "failed" at once, no write.
    from datetime import datetime, timedelta, timezone

    from boss_engine.db import begin
    from boss_engine.vigil import runs as vruns
    from boss_engine.vigil.store import store_from_settings

    t_end = datetime.now(timezone.utc).replace(microsecond=0)
    with begin() as c:
        folder = vruns.open_run(c, store_from_settings(get_settings()), org_id=org,
                                project_id=_ops, task_id=tid,
                                period_start=t_end - timedelta(days=7), period_end=t_end)
        c.execute(text("UPDATE vigil_task_runs SET vigil_run_id = :r WHERE workflow_run_id = :w"),
                  {"r": folder.manifest.run_id, "w": now["workflow_run_id"]})
        c.execute(text("UPDATE workflow_runs SET status = 'cancelled' WHERE id = :w"),
                  {"w": now["workflow_run_id"]})
    got = client.get(f"/v1/vigil/runs/{folder.manifest.run_id}").json()["run"]
    assert got["status"] == "failed"
    with begin() as c:
        stored = c.execute(text("SELECT status FROM vigil_runs WHERE run_id = :r"),
                           {"r": folder.manifest.run_id}).scalar()
    assert stored == "running"                       # nothing was written by the read
    assert client.get("/v1/vigil/tasks/vt_nosuchtask000/reports").status_code == 404
    assert client.get("/v1/vigil/reports/vr_nosuch/html").status_code in (403, 404)


def test_engines_list_what_the_agents_can_run_on(client, org, monkeypatch):
    from boss_engine.vigil import engines

    monkeypatch.setattr(engines, "_offered", lambda e: ("gpt-5-codex",) if e == "codex" else ())
    got = {e["engine"]: e for e in client.get("/v1/vigil/engines").json()["engines"]}
    assert got["codex"]["models"] == ["gpt-5-codex"] and "claude_code" in got


def test_mcp_sources_pick_a_profile_and_a_source_test_writes_nothing(client, org, store):
    """Grafana MCP (v1.5.3): the built-in grafana_mcp profile needs a datasource (validated,
    its tools filled in); Test reads once and writes nothing to the catalogue."""
    profiles = client.get("/v1/vigil/sources/profiles").json()["profiles"]
    assert [p["name"] for p in profiles][:2] == ["standard", "grafana_mcp"]
    assert next(p for p in profiles if p["name"] == "grafana_mcp")["needs_datasource"] is True
    bad = client.post("/v1/vigil/sources", json={"name": "G", "kind": "mcp", "config": {
        "server_id": "mcp_x", "profile": "grafana_mcp"}})
    assert bad.status_code == 422 and "datasource_uid" in bad.text
    good = client.post("/v1/vigil/sources", json={"name": "G", "kind": "mcp", "config": {
        "server_id": "mcp_x", "profile": "grafana_mcp",
        "profile_options": {"datasource_uid": "vm"}}})
    assert good.status_code == 201, good.text
    cfg = good.json()["source"]["config"]
    assert (cfg["query_tool"], cfg["dashboard_tool"]) == ("query_prometheus", "get_dashboard_by_uid")
    assert cfg["profile_options"] == {"datasource_uid": "vm"}
    # Detect is for profiles that pick a datasource, and needs the server in Operations.
    assert client.post("/v1/vigil/sources/detect-datasources",
                       json={"server_id": "mcp_none"}).status_code in (404, 409)

    ops = client.post("/v1/vigil/operations-project").json()["project"]["project_id"]
    floor = client.post("/v1/vigil/sources", json={"name": "Floor", "kind": "boss_floor",
                                                   "config": {"project_id": ops}}).json()["source"]

    from boss_engine.db import begin

    def snapshot():
        with begin() as c:
            return {t: c.execute(text(f"SELECT count(*), max(updated_at) FROM {t} WHERE org_id = :o"),
                                 {"o": org}).first()
                    for t in ("vigil_sources", "vigil_regions", "vigil_signal_sets", "vigil_tasks")}

    before = snapshot()
    got = client.post(f"/v1/vigil/sources/{floor['id']}/test")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["ok"] and body["query"] == "count(up)" and body["end"] - body["start"] == 3600
    assert isinstance(body["series"], int) and isinstance(body["points"], int)
    assert snapshot() == before
    assert client.post("/v1/vigil/sources/vs_nonexistent0/test").status_code == 404


def test_a_task_takes_several_signal_sets_and_single_set_tasks_migrate(client, org, store):
    """v1.5.3: one task over several dashboards. A task saved with the single signal_set_id
    reads as a one-item list, and the schema migration writes the list into it."""
    import re
    from pathlib import Path

    from boss_engine.db import begin
    from boss_engine.vigil.demo import demo_dashboard

    _ops, src, sset = _setup(client)
    hosts = dict(demo_dashboard(), uid="vigil-demo-hosts", title="Hosts")
    second = client.post("/v1/vigil/signal-sets/import", json={"dashboard": hosts, "name": "Hosts"})
    assert second.status_code == 201, second.text
    hset = second.json()["signal_set"]
    definition = {"name": "GW and hosts", "signal_set_ids": [sset["id"], hset["id"], sset["id"]],
                  "source_id": src["id"], "region_selector": {"groups": ["Highest traffic"]}}
    made = client.post("/v1/vigil/tasks", json={"definition": definition})
    assert made.status_code == 201, made.text
    d = made.json()["task"]["definition"]
    assert d["signal_set_ids"] == [sset["id"], hset["id"]] and d["signal_set_id"] == sset["id"]
    bad = client.post("/v1/vigil/tasks", json={"definition": {**definition,
                                                              "signal_set_ids": ["vss_nope0001"]}})
    assert bad.status_code == 422
    # An older task: only signal_set_id in its stored definition.
    old = client.post("/v1/vigil/tasks", json={"definition": {
        "name": "Old", "signal_set_id": sset["id"], "source_id": src["id"],
        "region_selector": {"groups": ["Highest traffic"]}}}).json()["task"]
    with begin() as c:
        c.execute(text("UPDATE vigil_task_versions SET definition = definition - 'signal_set_ids' "
                       "WHERE task_id = :t"), {"t": old["id"]})
    assert client.get(f"/v1/vigil/tasks/{old['id']}").json()["task"]["definition"][
        "signal_set_ids"] == [sset["id"]]                                  # read-migrated
    schema = (Path(__file__).resolve().parents[3] / "db" / "schema.sql").read_text()
    migration = re.search(r"UPDATE vigil_task_versions\s+SET definition = definition \|\| "
                          r".*?AND definition->>'signal_set_id' <> '';", schema, re.S).group(0)
    with begin() as c:
        c.execute(text(migration))
        c.execute(text(migration))                                         # idempotent
        stored = c.execute(text("SELECT definition FROM vigil_task_versions WHERE task_id = :t"),
                           {"t": old["id"]}).scalar()
    assert stored["signal_set_ids"] == [sset["id"]]
