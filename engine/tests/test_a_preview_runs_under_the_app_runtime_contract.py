"""A multi-service app's preview runs under the app runtime contract, and BOSS checks it back.

THE INCIDENT (Marquee Retail, Stage A, 2026-12: a Next.js storefront + an Express API + Postgres;
GAPS G26-G29, REVIEW_STAGE_A_2/3):

1. the preview's database was dropped mid-review (FATAL 57P01): the preview's lease was keyed by a
   substrate's id whose row start_preview_async had deleted, so the reaper saw no live preview;
2. the API bound 127.0.0.1:4100, outside the sandbox's loopback slice: refused, silently;
3. the preview checked `/` only, so a dead API under a live storefront read "running";
4. GET /v1/previews/{id} answered 404 and the log file carried another id;
5. the failure owner crashed: 'NoneType' object has no attribute 'create_job';
6. `next build` prerendered `/` against an API that was not up.

One test per item. The scripted fixture app (fixtures/multi_service_app: a web server on $PORT
that reads an internal API at request time, the API on the contract's first internal port with
/healthz and /readyz, a seed, boss.preview.services) is started for real for items 2 and 3.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import time
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import app_runtime_contract as contract
from boss_engine.services import failure_owner
from boss_engine.services import preview_service as ps

FIXTURE = Path(__file__).parent / "fixtures" / "multi_service_app"
REPO = Path(__file__).resolve().parents[2]
TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_http(port: int, path: str = "/", within: float = 15.0) -> None:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=1).read()
            return
        except OSError:
            time.sleep(0.2)
    raise AssertionError(f"nothing answered on {port}{path}")


@pytest.fixture()
def app_dir(tmp_path):
    dst = tmp_path / "app"
    shutil.copytree(FIXTURE, dst)
    return dst


# ── 1 + 4: one id for the row, its log, its sandbox and its database ──────────────────────────

@pytest.fixture()
def pg():
    engine = create_engine(TEST_DB, future=True)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT health, services FROM app_previews LIMIT 1"))
    except Exception as error:  # pragma: no cover - no test database here
        pytest.skip(f"boss_test unavailable: {error}")
    yield engine
    engine.dispose()


@pytest.fixture()
def run_id(pg):
    pid, rid = f"p_{uuid.uuid4().hex[:10]}", f"crun_{uuid.uuid4().hex[:20]}"
    with pg.begin() as c:
        wid = c.execute(text("SELECT workspace_id FROM projects LIMIT 1")).scalar()
        if wid is None:
            pytest.skip("boss_test has no workspace")
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, 'runtime contract test', :s)"), {"i": pid, "w": wid, "s": pid})
        c.execute(text("INSERT INTO code_task_runs (id, project_id, title) VALUES (:r, :p, 't')"),
                  {"r": rid, "p": pid})
    yield rid
    import contextlib

    for table in ("app_previews", "events", "app_logs", "code_task_runs"):
        with contextlib.suppress(Exception), pg.begin() as c:
            c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": pid})
    with contextlib.suppress(Exception), pg.begin() as c:
        c.execute(text("DELETE FROM projects WHERE id = :p"), {"p": pid})


def test_every_substrate_writes_the_id_the_start_handed_out(pg, run_id, monkeypatch, tmp_path):
    monkeypatch.setattr(ps, "PREVIEW_ROOT", tmp_path)
    monkeypatch.setattr(ps, "spawn_thread", lambda fn, **_kw: fn())
    seen: list[str] = []
    status_between: list[str] = []

    def first(engine, settings, rid, *, ttl_minutes=60):
        pid = ps._attempt_preview_id()
        seen.append(pid)
        with engine.begin() as c:
            c.execute(text(ps._preview_row_sql(
                "INSERT INTO app_previews (id,project_id,run_id,status,error,log_path,expires_at) "
                "SELECT :id, project_id, :r, 'failed', 'rootfs could not serve', :lg, now() "
                "FROM code_task_runs WHERE id = :r")),
                {"id": pid, "r": rid, "lg": ps.preview_log_path(pid)})
        return {"id": pid, "status": "failed", "error": "rootfs could not serve"}

    def second(engine, settings, rid, *, ttl_minutes=60):
        pid = ps._attempt_preview_id()
        seen.append(pid)
        with engine.begin() as c:
            status_between.append(c.execute(text(
                "SELECT status FROM app_previews WHERE id = :id"), {"id": pid}).scalar())
            c.execute(text(ps._preview_row_sql(
                "INSERT INTO app_previews (id,project_id,run_id,status,port,url,log_path,expires_at) "
                "SELECT :id, project_id, :r, 'running', 19001, 'http://127.0.0.1:19001', :lg, "
                "now() + interval '1 hour' FROM code_task_runs WHERE id = :r")),
                {"id": pid, "r": rid, "lg": ps.preview_log_path(pid)})
        Path(ps.preview_log_path(pid)).write_text("serving\n")
        return {"id": pid, "status": "running"}

    monkeypatch.setattr(ps, "_attempt_chain", lambda mode: [first, second])
    from boss_engine.config import Settings

    got = ps.start_preview_async(pg, Settings(), run_id)
    assert seen == [got["id"], got["id"]], "every substrate takes the id the start returned"
    assert status_between == ["starting"], "an intermediate failure never ends the preview"
    with pg.begin() as c:
        rows = c.execute(text("SELECT id FROM app_previews WHERE run_id = :r"),
                         {"r": run_id}).scalars().all()
    assert rows == [got["id"]], "one row per preview, never a second one folded and deleted"
    one = ps.get_preview(pg, got["id"])
    assert one is not None and one["id"] == got["id"] and one["status"] == "running"
    assert one["log"]["name"] == f"{got['id']}.log", "the log file carries the preview's own id"
    assert ps.get_preview(pg, "prev_does_not_exist") is None


def test_the_preview_database_is_keyed_and_reaped_by_the_preview_row(monkeypatch):
    """The reaper keeps a database whose preview row is live: with one id, the row it reads is the
    lease's own (the substrate row it used to read had been deleted)."""
    src = (REPO / "engine/boss_engine/services/build_services.py").read_text()
    assert "SELECT id FROM app_previews WHERE status IN ('starting', 'running')" in src
    preview_src = (REPO / "engine/boss_engine/services/preview_service.py").read_text()
    for substrate in ("def start_preview(", "def start_container_preview(", "def start_rootfs_preview("):
        body = preview_src.split(substrate, 1)[1].split("\ndef ", 1)[0]
        assert "_attempt_preview_id()" in body and 'make_id("prev")' not in body, substrate
        assert body.count("INSERT INTO app_previews") == body.count("text(_preview_row_sql("), \
            f"{substrate}: every row it writes may be the row the start already made"


def test_get_one_preview_is_a_declared_route():
    matrix = (REPO / "tests/identity/matrix.yaml").read_text()
    assert '"GET /v1/previews/{preview_id}": ["permit preview:read' in matrix


# ── 2: the port contract, given to the app and to the agents; a refused connect is said ─────

def test_the_build_prompt_carries_the_runtime_contract():
    from boss_engine.services.governed_code_task_service import _run_declaration_rule

    rule = _run_declaration_rule()
    for name in ("$PORT", contract.INTERNAL_PORT_START_ENV, contract.INTERNAL_PORT_END_ENV,
                 "$DATABASE_URL", contract.SERVICES_FILE, contract.SEED_FILE, "force-dynamic",
                 "wait -n"):
        assert name in rule, name


def test_the_docs_name_every_variable_of_the_contract():
    doc = (REPO / contract.DOC_PATH).read_text()
    for name in (contract.WEB_PORT_ENV, contract.INTERNAL_PORT_START_ENV,
                 contract.INTERNAL_PORT_END_ENV, contract.DATABASE_URL_ENV, contract.CONTRACT_ENV,
                 contract.SERVICES_FILE, contract.SEED_FILE, "port_refused", "prerender_needs_api",
                 "force-dynamic"):
        assert name in doc, name
    assert "APP_RUNTIME_CONTRACT.md" in (REPO / "mkdocs.community.yml").read_text()


def test_every_app_launch_is_told_its_internal_ports(tmp_path):
    env = ps.app_environment(tmp_path, 19001, ps.preview_internal_ports(None))
    assert env[contract.CONTRACT_ENV] == contract.CONTRACT_VERSION
    start, end = int(env[contract.INTERNAL_PORT_START_ENV]), int(env[contract.INTERNAL_PORT_END_ENV])
    assert end - start == 9
    fenced = SimpleNamespace(uid=61005, sealed=False, loopback_port_range=(21050, 21059))
    assert ps.preview_internal_ports(fenced) == {contract.INTERNAL_PORT_START_ENV: "21050",
                                                 contract.INTERNAL_PORT_END_ENV: "21059"}


@pytest.mark.parametrize("line", [
    "Error: connect ECONNREFUSED 127.0.0.1:4100",
    "curl: (7) Failed to connect to 127.0.0.1 port 4100 after 0 ms: Connection refused",
    "dial tcp 127.0.0.1:4100: connect: connection refused",
])
def test_a_refused_connect_outside_the_slice_names_the_fence(line):
    env = {"PORT": "19316", contract.INTERNAL_PORT_START_ENV: "24160",
           contract.INTERNAL_PORT_END_ENV: "24169"}
    why = contract.refused_connect_diagnosis(f"web up\n{line}\n", env)
    assert why and why.startswith("port_refused:")
    assert "4100" in why and "24160-24169" in why and "fence refused" in why
    kind, advice = ps._classify_start_failure(f"{why} app did not serve HTTP within timeout.")
    assert kind == "port_refused" and "BOSS_SANDBOX_LOOPBACK_PORT_START" in advice


def test_a_refused_connect_inside_the_slice_says_nothing_listened():
    env = {contract.INTERNAL_PORT_START_ENV: "24160", contract.INTERNAL_PORT_END_ENV: "24169"}
    why = contract.refused_connect_diagnosis("connect ECONNREFUSED 127.0.0.1:24160", env)
    assert why and "nothing was listening" in why


def test_a_failed_start_puts_the_diagnosis_in_its_log(tmp_path):
    log = tmp_path / "prev.log"
    log.write_text("Error: connect ECONNREFUSED 127.0.0.1:4100\n")
    env = {contract.INTERNAL_PORT_START_ENV: "24160", contract.INTERNAL_PORT_END_ENV: "24169"}
    why = ps.contract_diagnosis("app did not serve HTTP within timeout.", log.read_text(), env,
                                str(log))
    assert why.startswith("port_refused:")
    assert "[boss] port_refused:" in log.read_text()


# ── 2 + 3: the fixture app, started for real; every declared service checked, then again ────

def test_the_multi_service_fixture_is_checked_on_every_declared_service(app_dir, tmp_path):
    internal = ps.preview_internal_ports(None)
    api_port = int(internal[contract.INTERNAL_PORT_START_ENV])
    # The seed runs against the app's fresh database before it starts (here: writes a marker).
    assert ps.seed_preview_database(app_dir, app_dir, preview_id=f"prev_{uuid.uuid4().hex[:8]}",
                                    project_id=None, extra_env=internal) is None
    assert (app_dir / "seeded.txt").read_text() == "seeded"
    web_port, log = _free_port(), tmp_path / "prev.log"
    command = ["sh", "-c", (app_dir / "boss.preview.command").read_text().strip()]
    proc, _hint = ps.launch_app(app_dir, command, str(log), port=web_port, extra_env=internal)
    try:
        _wait_http(web_port, "/healthz")
        _wait_http(api_port, "/healthz")
        env = {**internal, "PORT": str(web_port)}
        services, report = ps.preview_services_health(
            app_dir, app_dir, web_port=web_port, web_health=ps.preview_health_path(app_dir),
            env=env, log_path=str(log), within=10)
        assert [s["name"] for s in services] == ["web", "api"]
        assert services[1]["port"] == api_port and services[1]["reachable_by_app"] is True
        assert report["state"] == "ok", report
        # The API dies; the web server keeps serving (the fixture's `wait $WEB $API`, as in the
        # incident). `/` still answers 200, so a check of `/` alone would call this healthy.
        os.kill(int((app_dir / "api.pid").read_text()), signal.SIGKILL)
        time.sleep(0.3)
        page = urllib.request.urlopen(f"http://127.0.0.1:{web_port}/", timeout=3).read()
        assert b"unavailable" in page
        time.sleep(0.3)
        again = contract.check_services(services, log_text=log.read_text(), env=env)
        assert again["state"] == "degraded"
        assert any(r.startswith("api:") and "refused" in r for r in again["reasons"]), again
        assert any("nothing was listening" in r for r in again["reasons"]), again
    finally:
        proc.kill()


def test_a_declared_service_outside_the_slice_is_degraded_even_when_it_answers(tmp_path):
    import http.server
    import threading

    server = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        declared, refused = contract.parse_services(json.dumps(
            [{"name": "api", "port": port, "health": "/"}]))
        assert refused is None
        env = {contract.INTERNAL_PORT_START_ENV: "24160", contract.INTERNAL_PORT_END_ENV: "24169"}
        services = contract.resolved_services(None, "/", declared, env)
        report = contract.check_services(services, env=env)
        assert report["state"] == "degraded"
        assert "outside the ports the app may reach" in report["reasons"][0]
    finally:
        server.shutdown()


@pytest.mark.parametrize("raw, why", [
    ("not json", "not JSON"),
    ('[{"name": "api", "health": "/healthz"}]', "names no port"),
    ('[{"name": "api", "port": 24160}]', "no health or ready path"),
    ('[{"name": "api", "port_env": "lower-case", "health": "/h"}]', "environment variable name"),
])
def test_a_bad_services_declaration_is_refused_by_name(raw, why):
    services, refused = contract.parse_services(raw)
    assert services == [] and refused and why in refused


def test_the_monitor_marks_a_running_preview_degraded(pg, run_id, tmp_path):
    pid = f"prev_{uuid.uuid4().hex[:20]}"
    dead = _free_port()
    log = tmp_path / f"{pid}.log"
    log.write_text("listening\n")
    services = [{"name": "api", "role": "internal", "port": dead, "health": "/healthz",
                 "ready": None, "reachable_by_app": True}]
    with pg.begin() as c:
        c.execute(text(
            "INSERT INTO app_previews (id, project_id, run_id, status, log_path, services, health, "
            "expires_at) SELECT :id, project_id, :r, 'running', :lg, CAST(:s AS JSONB), "
            "CAST(:h AS JSONB), now() + interval '1 hour' FROM code_task_runs WHERE id = :r"),
            {"id": pid, "r": run_id, "lg": str(log), "s": json.dumps(services),
             "h": json.dumps({"state": "ok"})})
    ps.monitor_preview_health(pg)
    with pg.begin() as c:
        health = c.execute(text("SELECT health FROM app_previews WHERE id = :id"),
                           {"id": pid}).scalar()
        kinds = c.execute(text("SELECT event_type FROM events WHERE entity_id = :id"),
                          {"id": pid}).scalars().all()
    assert health["state"] == "degraded" and health["reasons"][0].startswith("api:")
    assert "app_preview.degraded" in kinds
    assert "[boss] preview degraded" in log.read_text()


# ── 5: the failure owner's retry always has a job service ──────────────────────────────────

def test_the_sweep_hands_every_surface_a_job_service(monkeypatch):
    built = []

    class FakeJobs:
        def __init__(self, settings):
            built.append(settings)

        def create_job(self, *_a, **_k):
            return {"id": "job_1"}

    monkeypatch.setattr("boss_engine.services.jobs.JobLeaseService", FakeJobs)
    got_jobs = []

    class Surface:
        def failed(self, c, since, pid=None):
            return [failure_owner.Item("preview", "preview:crun_x", "prev_x", None, "t", "e", None,
                                       {"run_id": "crun_x"})]

    monkeypatch.setattr(failure_owner, "SURFACES", {"preview": Surface()})
    monkeypatch.setattr(failure_owner, "_own",
                        lambda engine, settings, jobs, surface, item, now, budget:
                        got_jobs.append(jobs) or failure_owner.FIXING)
    monkeypatch.setattr(failure_owner, "reconcile", lambda *a, **k: {})
    engine = create_engine("sqlite+pysqlite:///:memory:")
    failure_owner.sweep(engine, SimpleNamespace(), only=["preview"])
    assert got_jobs and got_jobs[0] is not None
    assert got_jobs[0].create_job(None)["id"] == "job_1", "the real service, built on first use"
    assert len(built) == 1


def test_a_preview_app_fix_retry_reaches_create_job(monkeypatch):
    calls = []

    def retry_code_task(engine, settings, jobs, run_id, **kw):
        calls.append(jobs.create_job)        # 'NoneType' object has no attribute 'create_job'
        return {"run_id": "crun_fix"}

    class FakeJobs:
        def __init__(self, settings):
            pass

        def create_job(self, *_a, **_k):
            return {}

    monkeypatch.setattr("boss_engine.services.jobs.JobLeaseService", FakeJobs)
    monkeypatch.setattr("boss_engine.services.code_task_service.retry_code_task", retry_code_task)
    item = failure_owner.Item("preview", "preview:crun_x", "prev_x", "p", "t", "no page", None,
                              {"run_id": "crun_x", "failure_kind": "no_page_at_root"})
    jobs = failure_owner.jobs_or_on_demand(None, SimpleNamespace())
    said = failure_owner.Previews().retry(None, SimpleNamespace(), jobs, item,
                                          cls=failure_owner.APP, attempt=1, note="")
    assert calls and "crun_fix" in said


# ── 6: Next.js prerendering against a missing API is its own failure kind ───────────────────

NEXT_BUILD_OUTPUT = """
   Generating static pages (0/9) ...
Error occurred prerendering page "/". Read more: https://nextjs.org/docs/messages/prerender-error
TypeError: fetch failed
    at node:internal/deps/undici/undici:13502:13
  [cause]: Error: connect ECONNREFUSED 127.0.0.1:4100
Export encountered errors on following paths:
	/page: /
"""


def test_a_prerender_failure_is_reported_as_prerender_needs_api(tmp_path):
    why = contract.prerender_failure(NEXT_BUILD_OUTPUT)
    assert why and why.startswith("prerender_needs_api:") and '"/"' not in why
    assert "(/)" in why and "force-dynamic" in why
    full = ps.contract_diagnosis("the app exited (code 1) before serving HTTP: error: ...",
                                 NEXT_BUILD_OUTPUT, {}, None)
    kind, advice = ps._classify_start_failure(full, exited=True)
    assert kind == "prerender_needs_api" and "dynamic" in advice


def test_the_composed_template_brief_names_the_contract():
    src = (REPO / "engine/boss_engine/templates/compose.py").read_text()
    assert "app_runtime_contract.DOC_PATH" in src and "SERVICES_FILE" in src
