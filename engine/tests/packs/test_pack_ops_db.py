"""Pack ops on a real database (skipped without BOSS_TEST_DATABASE_URL): installing a pack loads
its ops section into pack_ops_objects (dashboards and alert rules rendered), an upgrade replaces
it, an uninstall removes it (and its Grafana files), each audited; and the companion loop keeps
pack incidents on BOSS's incident tables — ids, stages and references in Postgres, the finding,
the root-cause card and the verification on the Vigil store (the Vigil data rule) — with every
stage in the event log. Root cause also runs through BOSS's real agent step on the scripted
conformance engine."""
from __future__ import annotations

import copy
import json
import uuid

import pytest
import yaml
from sqlalchemy import text

from boss_engine.packs import seal, service
from boss_engine.packs import ops as pack_ops
from boss_engine.vigil import companion as cp

from . import ops_sample_app as sample
from ._fixtures import REPO_ROOT, hello_pack

CASE_OPS = REPO_ROOT / "packs" / "case-management" / "ops" / "ops.yaml"


@pytest.fixture()
def pg():
    from tests._obs_seed import pg_engine

    return pg_engine()


@pytest.fixture()
def project(pg):
    tag = uuid.uuid4().hex[:10]
    org, ws, pid = f"org_pkops_{tag}", f"ws_pkops_{tag}", f"pkops-{tag}"
    with pg.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, :o)"), {"o": org})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, :w)"),
                  {"w": ws, "o": org})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:p, :w, :p, :p)"), {"p": pid, "w": ws})
    return org, pid


def _manifest(version: str = "1.0.0", drop_alert: str = "") -> dict:
    m = hello_pack()
    m["pack"]["version"] = version
    ops = yaml.safe_load(CASE_OPS.read_text())
    ops["alerts"] = [a for a in ops["alerts"] if a["name"] != drop_alert]
    m["ops"] = ops
    return seal(m)


def _events(c, pid: str, prefix: str) -> list[dict]:
    return [dict(r) for r in c.execute(text(
        "SELECT event_type, data FROM events WHERE project_id = :p AND event_type LIKE :t "
        "ORDER BY created_at, id"), {"p": pid, "t": prefix + "%"}).mappings().all()]


def test_install_loads_the_ops_upgrade_replaces_them_uninstall_removes_them(pg, project,
                                                                             tmp_path):
    _, pid = project
    ops = yaml.safe_load(CASE_OPS.read_text())
    with pg.begin() as c:
        service.install(c, pid, _manifest(), actor="test")
        got = pack_ops.objects(c, pid, "hello-pack")
        assert len(got["vigil_task"]) == len(ops["vigil_tasks"])
        assert len(got["slo"]) == len(ops["slos"]) and len(got["alert"]) == len(ops["alerts"])
        dash = got["dashboard"][0]["rendered"]
        assert dash["uid"] == pack_ops.project_uid("boss-pack-case-desk-ops", pid)
        assert dash["panels"]
        uid = dash["uid"]
        assert all(a["rendered"]["expr"] for a in got["alert"])
        by_name = lambda xs: sorted(xs, key=lambda t: t["name"])  # noqa: E731
        assert by_name(pack_ops.ops_of(c, pid, "hello-pack")["vigil_tasks"]) == \
            by_name(ops["vigil_tasks"])
        loaded = _events(c, pid, "pack_ops.loaded")
        assert loaded[-1]["data"]["counts"]["vigil_task"] == len(ops["vigil_tasks"])

    # Grafana provisioning: the pack's dashboard is written beside the per-app ones.
    with pg.begin() as c:
        assert uid in pack_ops.write_dashboards(c, str(tmp_path))
    assert json.loads((tmp_path / f"{uid}.json").read_text())["panels"]

    with pg.begin() as c:
        service.upgrade(c, pid, "hello-pack",
                        _manifest("1.1.0", drop_alert="case-store-saturation"), actor="test")
        names = {a["name"] for a in pack_ops.objects(c, pid, "hello-pack")["alert"]}
        assert "case-store-saturation" not in names and "case-api-error-rate" in names

    with pg.begin() as c:
        service.uninstall(c, pid, "hello-pack", retention="keep", actor="test")
        assert pack_ops.objects(c, pid, "hello-pack") == {}
        assert _events(c, pid, "pack_ops.unloaded")
        pack_ops.write_dashboards(c, str(tmp_path))      # no pack owns it now: removed
    assert not (tmp_path / f"{uid}.json").exists()


def test_the_loop_keeps_pack_incidents_on_the_incident_tables(pg, project, tmp_path,
                                                              monkeypatch):
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    from boss_engine.vigil.store import LocalStore

    org, pid = project
    store = LocalStore(tmp_path / "vigil")
    app = sample.SampleCaseApp(tmp_path / "app", now=sample.EPOCH + 10 * sample.DAY + 36000)
    build = sample.ScriptedGovernedBuild(app)
    with pg.begin() as c:
        service.install(c, pid, _manifest(), actor="test")
        ops = pack_ops.ops_of(c, pid, "hello-pack")

    def tick() -> None:
        with pg.begin() as c:
            ledger = cp.IncidentLedger(c, pid, org_id=org, store=store)
            cp.Companion("hello-pack", ops, sample.ports_for(
                app, build, investigate=cp.scripted_investigator), ledger).tick()

    tick()
    app.inject_fault("n_plus_one", "release r2: load case notes one by one")
    app.advance(30 * 60)
    tick()
    build.merge("crun_sfix0001")
    tick()
    app.advance(35 * 60)
    tick()

    with pg.begin() as c:
        rows = c.execute(text("SELECT id, status, finalize_ctx FROM incidents WHERE "
                              "project_id = :p ORDER BY first_seen"), {"p": pid}).mappings().all()
        assert len(rows) == 2 and {r["status"] for r in rows} == {"resolved"}
        inc = rows[0]
        state = inc["finalize_ctx"]["pack_ops"]
        assert state["stage"] == "closed" and state["build"]["ref"] == "crun_sfix0001"
        # THE DATA RULE: the card's prose is on the Vigil store, never in the row.
        assert "release r2" not in json.dumps(inc["finalize_ctx"])
        card = json.loads(store.read(state["card_file"]["key"]).decode())
        assert "release r2" in card["cause"]
        kinds = [r[0] for r in c.execute(text(
            "SELECT kind FROM incident_evidence WHERE incident_id = :i ORDER BY seq"),
            {"i": inc["id"]}).all()]
        assert kinds[:2] == ["signal", "rca_hypothesis"] and "verification" in kinds
        rem = c.execute(text("SELECT code_task_run_id, status, pull_request_url FROM "
                             "remediations WHERE incident_id = :i"),
                        {"i": inc["id"]}).mappings().all()
        assert [(r["code_task_run_id"], r["status"]) for r in rem] == [("crun_sfix0001",
                                                                        "completed")]
        stages = [e["event_type"].split(".")[-1] for e in _events(c, pid, "pack_ops.incident.")
                  if e["data"]["task"] == "api-error-rate"]
        assert stages == list(cp.STAGES)
    with pg.begin() as c:                       # leave no pack dashboards for other tests
        service.uninstall(c, pid, "hello-pack", retention="purge", actor="test")


def test_root_cause_runs_through_the_real_agent_step_on_the_scripted_engine(pg, monkeypatch):
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    from boss_engine.config import get_settings
    from boss_engine.vigil import operations
    from boss_engine.vigil.settings import VigilSettings

    oid = f"org_pkops_{uuid.uuid4().hex[:8]}"
    with pg.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'Pack ops')"), {"o": oid})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'P5')"),
                  {"w": f"ws_{oid}", "o": oid})
        pid = operations.ensure(c, get_settings(), oid, actor="test")["project_id"]
    vs = VigilSettings().merged({"root_cause": {"engine": "scripted"}})
    w = cp.watches("case-management", yaml.safe_load(CASE_OPS.read_text()))[2]
    inc = {"id": "inc_probe", "title": "api-error-rate on the data plane",
           "finding": {"start": 1_000, "end": 2_000, "signal": w.metric["name"],
                       "kind": "threshold"}}
    facts = cp._facts_for(w, inc, [{"kind": "deploy", "at": 900, "title":
                                    "release r2: load case notes one by one", "ref": "r2",
                                    "source": "boss"}], None)
    from boss_engine.vigil.rootcause import ASK

    with pg.begin() as c:
        got = cp.agent_investigator(c, get_settings(), pid, vs)(ASK, copy.deepcopy(facts))
    assert "release r2" in str(got.get("cause")) and got.get("suggested_fix")
    assert got["engine"] == "scripted" and str(got["agent_run_id"]).startswith("arun")
