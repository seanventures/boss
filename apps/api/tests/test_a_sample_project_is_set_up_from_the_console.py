"""A SAMPLE PROJECT IS SET UP FROM THE CONSOLE (BOSSAPP-1592; wireframes H–L).

The API partner onboarding sample on the Northgate sample gateway was set up by a test driver:
a project, the fixture repo copied into an import folder and committed by hand, the seats, the
config targets through an in-process engine call, a stand-in gateway the driver ran itself. A
design partner must do it from the console alone. These tests press the console's buttons on the
real routes, signed in, under enforce:

  · GET /v1/samples lists the samples in the gallery's order, and the org's project once made;
  · POST /v1/samples/{key}/setup makes every row for real: the project, the repo shipped in the
    image (committed here), the workflow and its pack, the agents with Passports, the stand-in
    gateway answering on its port, staging and production config targets, the seats (only the
    vacant ones, only the person) — and a second press finds it and writes nothing new;
  · after a restart (no live job) GET …/setup reads the same rows from what exists;
  · a busy port fails only the gateway row, with its fixes; Use :<port> finishes it and its
    targets; Finish without a gateway leaves Try it waiting with the reason;
  · Try it starts Onboard a config file with the partner's file as the run's input;
  · Reset puts the repo and the stand-ins' files back as shipped;
  · a person without project:create is refused; one without approval_rule:manage gets "Owner
    sets this" on the seats row and the setup still finishes.
"""
from __future__ import annotations

import socket
import urllib.request

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.services import local_repo, sample_projects, standin_gateway

KEY = "api-partner-onboarding"
SHIPPED = sample_projects.sample_dir("northgate-gateway")


@pytest.fixture
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def sandboxed(tmp_path, monkeypatch):
    repos = tmp_path / "sample-repos"
    repos.mkdir()
    monkeypatch.setattr(local_repo, "root", lambda settings=None: repos)
    monkeypatch.setattr(standin_gateway, "root", lambda settings=None: tmp_path / "sample-gateways")
    monkeypatch.setattr(standin_gateway, "this_host", lambda: "127.0.0.1")
    sample_projects._JOBS.clear()  # noqa: SLF001
    sample_projects._LATEST.clear()  # noqa: SLF001
    yield
    standin_gateway.stop_all()


def _world(engine, *, second_person: bool = True) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    w.claimed()
    w.owner = w.person("sample-owner")
    w.bind(w.owner, "owner")
    if second_person:
        # A second active person: the single-operator waiver is off, as on a team's install.
        w.alice = w.person("sample-alice")
        w.bind(w.alice, "operator", project=w.project_a)
    return w


def _setup(world, client, ctx=None, **body):
    with world.acting_as(ctx or world.ctx(world.owner)):
        return client.post(f"/v1/samples/{KEY}/setup", json={"wait": True, **body})


def _get(world, client, path, ctx=None):
    with world.acting_as(ctx or world.ctx(world.owner)):
        return client.get(path)


def _rows(job):
    return {r["key"]: r for r in job["rows"]}


def _said(job) -> str:
    return "; ".join(f"{r['key']}={r['state']} {r.get('error') or r.get('line') or ''}"[:200]
                     for r in job.get("rows") or [])


def _free_or_skip(port: int) -> None:
    if not standin_gateway.port_free(port):
        pytest.skip(f"port {port} is taken on this machine")


def test_the_gallery_lists_the_samples_in_order(engine, client):
    world = _world(engine)
    got = _get(world, client, "/v1/samples")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["enabled"] is True
    assert [i["key"] for i in body["items"]] == ["hello-world", KEY, "data-quality", "aml"]
    gw = body["items"][1]
    assert gw["existing"] is None and gw["kind"] == "gateway"
    assert [r["key"] for r in gw["rows"]] == ["project", "repo", "workflow", "agents", "gateway",
                                              "targets", "approvers"]


def test_one_press_sets_the_whole_sample_up_for_real(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    _free_or_skip(18080)
    _free_or_skip(18081)
    world = _world(engine)
    with engine.begin() as db:   # a fresh org: nobody holds the approval seats yet
        db.execute(text("DELETE FROM identity_approval_seats WHERE org_id = :o"), {"o": world.org})
    got = _setup(world, client)
    assert got.status_code == 200, got.text
    job = got.json()
    assert job["state"] == "done", _said(job)
    pid = job["project_id"]
    with engine.connect() as db:
        project = db.execute(text("SELECT name, sample_key FROM projects WHERE id = :p"),
                             {"p": pid}).mappings().one()
        assert project["sample_key"] == KEY and project["name"].startswith("Northgate Gateway")
        # THE REPO: shipped in the image, committed here, with its own checker and rules.
        binding = db.execute(text(
            "SELECT owner, name, host FROM github_repository_bindings WHERE project_id = :p "
            "AND status = 'active'"), {"p": pid}).mappings().one()
        assert binding["host"] == "local"
        bare = local_repo.bare_path(binding["owner"], binding["name"])
        paths = set(local_repo.list_paths(bare, "main"))
        assert {".boss/rulesets/northgate.yaml", "cmd/gwlint/main.go", "go.mod"} <= paths
        # THE WORKFLOW and the pack's copy.
        keys = {r[0]: r[1] for r in db.execute(text(
            "SELECT workflow_key, marketplace_pack_id FROM workflow_definitions "
            "WHERE project_id = :p AND status = 'active'"), {"p": pid}).all()}
        assert "onboard_config_file" in keys
        # API gateway onboarding: the pack's copy, or the project's own Northgate workflow of
        # that key (a new project is seeded with it); either way it is here.
        assert "api_gateway_onboarding" in keys
        assert db.execute(text("SELECT count(*) FROM roles WHERE project_id = :p"), {"p": pid}).scalar() > 0
        # THE TARGETS: staging and production config directories behind the stand-in.
        targets = {r["environment"]: dict(r) for r in db.execute(text(
            "SELECT environment, target_kind, status, health_checks FROM deployment_targets "
            "WHERE project_id = :p"), {"p": pid}).mappings().all()}
        assert set(targets) == {"staging", "production"}
        assert all(t["target_kind"] == "config_dir" and t["status"] == "active" for t in targets.values())
        # THE SEATS: vacant ones, filled with the person who set it up — nobody else.
        seats = db.execute(text("SELECT seat_key, principal_id FROM identity_approval_seats "
                                "WHERE org_id = :o"), {"o": world.org}).all()
        assert {s for s, _ in seats} >= {"ceo", "cao"} and {p for _, p in seats} == {world.owner.id}
    # THE GATEWAY answers on its port, as the targets' health checks will ask.
    health = targets["staging"]["health_checks"][0]["url"]
    with urllib.request.urlopen(health, timeout=5) as r:
        assert r.status == 200
    # THE GALLERY now says Open.
    listed = {i["key"]: i for i in _get(world, client, "/v1/samples").json()["items"]}
    assert listed[KEY]["existing"]["project_id"] == pid
    # A SECOND PRESS finds it and writes nothing new.
    again = _setup(world, client).json()
    assert again["project_id"] == pid and "already here" in _rows(again)["project"]["line"]
    with engine.connect() as db:
        assert db.execute(text("SELECT count(*) FROM projects WHERE sample_key = :k AND workspace_id = :w"),
                          {"k": KEY, "w": world.workspace}).scalar() == 1
    # AFTER A RESTART (no live job), the rows are read from what exists.
    sample_projects._JOBS.clear()  # noqa: SLF001
    sample_projects._LATEST.clear()  # noqa: SLF001
    derived = _get(world, client, f"/v1/samples/{KEY}/setup").json()
    assert derived["live"] is False and derived["project_id"] == pid and derived["state"] == "done", derived
    # TRY IT: the partner's files, ready, and production needs people who did not start the run.
    tried = _get(world, client, f"/v1/samples/{KEY}/try").json()
    assert tried["ready"] is True and tried["workflow_key"] == "onboard_config_file"
    assert [f["key"] for f in tried["files"]] == ["partner-bad", "partner-corrected", "partner-unsafe"]
    assert tried["approvals"]["needs_second"] is True and tried["approvals"]["needed"] == 2
    assert tried["approvals"]["href"] == "/identity/seats"


def _start(client, body):
    """A start as the console makes it: a 409 consent_required answered as the consent sheet
    answers it ("For this run only"), then the same start again."""
    out = client.post("/v1/delivery-workflows/start", json=body)
    ask = out.json().get("detail") if out.status_code == 409 else None
    ask = ask if isinstance(ask, dict) else (out.json() if out.status_code == 409 else None)
    if not isinstance(ask, dict) or ask.get("error") != "consent_required":
        return out
    grant = {"agents": [a["id"] for a in ask.get("agents") or []],
             "permissions": list(ask.get("permissions") or []),
             "projects": list(ask.get("projects") or []), "kind": "task",
             "purpose": ask.get("task") or "Try it"}
    if ask.get("task_run_id"):
        grant["task_run_id"] = ask["task_run_id"]
    if not any(d.get("kind") == "task" for d in ask.get("durations") or []):
        grant["kind"], grant["days"] = "standing", 1
    local = ask.get("local") or {}
    if local.get("repos"):
        grant["local"] = {"repos": list(local["repos"])}
    granted = client.post("/v1/identity/me/delegations", json=grant)
    assert granted.status_code in (200, 201), granted.text
    return client.post("/v1/delivery-workflows/start", json=body)


def test_try_it_starts_the_run_with_the_partners_file(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    world = _world(engine)
    job = _setup(world, client).json()
    assert job["state"] == "done", _said(job)
    pid = job["project_id"]
    with world.acting_as(world.ctx(world.owner)):
        started = _start(client, {
            "project_id": pid, "workflow_key": "onboard_config_file",
            "sample_input": "partner-bad", "dedupe_key": "try-bad-1"})
        # ON ANOTHER PROJECT the partner's file is refused, in words.
        elsewhere = client.post("/v1/delivery-workflows/start", json={
            "project_id": world.project_a, "workflow_key": "onboard_config_file",
            "sample_input": "partner-bad", "dedupe_key": "try-bad-2"})
    assert elsewhere.status_code in (403, 409), elsewhere.text
    if elsewhere.status_code == 409:
        assert "not_the_sample" in elsewhere.text
    if started.status_code == 409 and "readiness" in started.text:
        # No model on this test install: the person's "Start anyway" (the readiness sheet), as
        # the console's Try it shows it.
        missing = [m["key"] for m in started.json()["detail"]["readiness"]["missing"]]
        with world.acting_as(world.ctx(world.owner)):
            started = _start(client, {
                "project_id": pid, "workflow_key": "onboard_config_file",
                "sample_input": "partner-bad", "dedupe_key": "try-bad-1", "start_anyway": missing})
    assert started.status_code in (200, 201), started.text
    body = started.json()
    run_id = (body.get("run") or body)["id"]
    with engine.connect() as db:
        run_input = db.execute(text("SELECT input FROM workflow_runs WHERE id = :r"),
                               {"r": run_id}).scalar()
    # The partner's file as shipped, line for line (the stored input masks the inline secret,
    # as it does for any start).
    shipped = (SHIPPED / "partner" / "lumen-pay.bad.yaml").read_text().splitlines()
    stored = str(run_input["start_from_content"]).splitlines()
    assert len(stored) == len(shipped)
    assert [a for a, b in zip(stored, shipped) if a != b] == ['      api_key: "[SECRET]"']
    assert run_input["target_path"] == "config/tenants/lumen-pay.yaml"
    assert run_input["title"] == sample_projects.TRY_TITLE


def test_a_busy_port_fails_only_the_gateway_row_and_its_fix_finishes_it(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    world = _world(engine)
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        holder.bind(("127.0.0.1", 0))   # the address the stand-in binds (this_host, patched)
        holder.listen(1)
        busy = holder.getsockname()[1]
        job = _setup(world, client, gateway={"mode": "standin", "ports": {"staging": busy}}).json()
        rows = _rows(job)
        assert job["state"] == "partial", _said(job)
        assert rows["gateway"]["state"] == "failed" and f"{busy} in use" in rows["gateway"]["error"]
        choices = [f["choice"] for f in rows["gateway"]["fixes"]]
        assert choices[:1] == ["port"] and "connect" in choices and "skip" in choices
        assert rows["targets"]["state"] == "failed"
        assert all(rows[k]["state"] == "done" for k in ("project", "repo", "workflow", "agents", "approvers")), _said(job)
        free = rows["gateway"]["fixes"][0]["port"]
        with world.acting_as(world.ctx(world.owner)):
            fixed = client.post(f"/v1/samples/{KEY}/setup/rows/gateway/retry",
                                json={"choice": "port", "port": free, "wait": True})
        assert fixed.status_code == 200, fixed.text
        after = _rows(fixed.json())
        assert after["gateway"]["state"] == "done" and f":{free}" in after["gateway"]["line"]
        assert after["targets"]["state"] == "done" and fixed.json()["state"] == "done"
    finally:
        holder.close()


def test_finish_without_a_gateway_leaves_try_it_waiting_with_its_reason(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    world = _world(engine)
    none = _setup(world, client, gateway={"mode": "none"}).json()
    rows = _rows(none)
    assert rows["gateway"]["state"] == "skipped" and rows["targets"]["state"] == "skipped"
    assert [f["choice"] for f in rows["gateway"]["fixes"]] == ["standin", "connect"]
    assert none["state"] == "done", _said(none)
    tried = _get(world, client, f"/v1/samples/{KEY}/try").json()
    assert tried["ready"] is False and "gateway" in tried["reason"]
    # The gateway row's own fix later — after a restart (no live job): the stand-in after all,
    # and the targets with it.
    sample_projects._JOBS.clear()  # noqa: SLF001
    sample_projects._LATEST.clear()  # noqa: SLF001
    seen = _rows(_get(world, client, f"/v1/samples/{KEY}/setup").json())
    assert [f["choice"] for f in seen["gateway"]["fixes"]] == ["standin", "connect"]
    _free_or_skip(18080)
    _free_or_skip(18081)
    with world.acting_as(world.ctx(world.owner)):
        later = client.post(f"/v1/samples/{KEY}/setup/rows/gateway/retry",
                            json={"choice": "standin", "wait": True})
    assert later.status_code == 200, later.text
    after = _rows(later.json())
    assert after["gateway"]["state"] == "done" and after["targets"]["state"] == "done", after
    assert _get(world, client, f"/v1/samples/{KEY}/try").json()["ready"] is True


def test_reset_puts_the_repo_and_the_stand_in_files_back(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    world = _world(engine)
    job = _setup(world, client).json()
    pid = job["project_id"]
    deployed = standin_gateway.tenants_dir(main.settings, pid, "staging") / "lumen-pay.yaml"
    deployed.write_text("tenant: lumen-pay\n")
    with world.acting_as(world.ctx(world.owner)):
        out = client.post(f"/v1/samples/{KEY}/reset", json={})
    assert out.status_code == 200, out.text
    body = out.json()
    assert body["ok"] is True and "staging/lumen-pay.yaml" in body["removed"]
    assert not deployed.exists()
    with engine.connect() as db:
        binding = db.execute(text("SELECT owner, name FROM github_repository_bindings WHERE "
                                  "project_id = :p AND status = 'active'"), {"p": pid}).mappings().one()
    assert "go.mod" in local_repo.list_paths(local_repo.bare_path(binding["owner"], binding["name"]), "main")


def test_without_project_create_the_setup_is_refused(engine, client):
    world = _world(engine)
    viewer = world.person("sample-viewer")
    world.bind(viewer, "viewer", project=world.project_a)
    got = _setup(world, client, ctx=world.ctx(viewer))
    assert got.status_code == 403, got.text
    assert "project:create" in got.text


def test_an_unknown_sample_and_hello_world_say_why(engine, client):
    world = _world(engine)
    assert _setup(world, client).status_code in (200,)  # the real one is fine
    sample_projects._JOBS.clear()  # noqa: SLF001
    sample_projects._LATEST.clear()  # noqa: SLF001
    with world.acting_as(world.ctx(world.owner)):
        unknown = client.post("/v1/samples/nope/setup", json={})
        hello = client.post("/v1/samples/hello-world/setup", json={})
        missing = client.get("/v1/samples/aml/setup")
    assert unknown.status_code == 404 and unknown.json()["error"] == "unknown_sample"
    assert hello.status_code == 409 and hello.json()["error"] == "not_a_setup_sample"
    assert missing.status_code == 404 and missing.json()["error"] == "not_set_up"


@pytest.mark.parametrize("key, workflow", [("aml", "aml_alert_investigation"),
                                           ("data-quality", "dq_incident_rca")])
def test_a_banking_sample_is_one_action_not_three_areas(engine, client, key, workflow):
    """Wireframe M: one button makes the knowledge-graph project, loads the Knowledge Graph's
    own sample (data, pack, stand-in connectors) and adds its workflows."""
    world = _world(engine)
    with world.acting_as(world.ctx(world.owner)):
        got = client.post(f"/v1/samples/{key}/setup", json={"wait": True})
    assert got.status_code == 200, got.text
    job = got.json()
    assert [r["key"] for r in job["rows"]] == ["project", "knowledge", "agents"]
    assert job["state"] == "done", job
    with engine.connect() as db:
        kind = db.execute(text("SELECT project_type FROM projects WHERE id = :p"),
                          {"p": job["project_id"]}).scalar()
        have = db.execute(text("SELECT 1 FROM workflow_definitions WHERE project_id = :p AND "
                               "workflow_key = :k"), {"p": job["project_id"], "k": workflow}).first()
    assert kind == "knowledge_graph" and have is not None
    tried = _get(world, client, f"/v1/samples/{key}/try").json()
    assert tried["project_id"] == job["project_id"] and tried["open_tab"] == "documents"


# ── the exceptions a sample opens are its own, and nobody else's (security review of #485) ──

def test_the_sample_folder_is_only_its_own_projects_and_only_on_this_machine(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    from boss_engine.services import config_deploy

    world = _world(engine)
    job = _setup(world, client, gateway={"mode": "none"}).json()
    pid = job["project_id"]
    mine = str(standin_gateway.tenants_dir(main.settings, pid, "staging"))
    with engine.begin() as c:
        # The sample project's own folder, on this machine: allowed.
        found, project = config_deploy._sample_dir(c, main.settings, pid, mine, None)  # noqa: SLF001
        assert found == mine and project == pid
        assert config_deploy.root_problem(main.settings, mine, found) is None
        # ANOTHER project (no sample key) naming the sample's folder: refused.
        other, _ = config_deploy._sample_dir(c, main.settings, world.project_a, mine, None)  # noqa: SLF001
        assert other is None and config_deploy.root_problem(main.settings, mine, other)
        # ITS OWN project with a Fleet host: the folder is never a host's.
        hosted, _ = config_deploy._sample_dir(c, main.settings, pid, mine, "host_1")  # noqa: SLF001
        assert hosted is None and config_deploy.root_problem(main.settings, mine, hosted)
        # Another folder under the sample root (a sibling project's): refused.
        sibling = str(standin_gateway.tenants_dir(main.settings, "someone-else", "staging"))
        assert config_deploy._sample_dir(c, main.settings, pid, sibling, None) == (None, None)  # noqa: SLF001
    # Through the route: a non-sample project's target under the sample folder is refused.
    with world.acting_as(world.ctx(world.owner)):
        refused = client.post(f"/v1/projects/{world.project_a}/config-targets", json={
            "app_name": "Elsewhere", "environment": "staging", "directory": mine,
            "health_url": "http://192.0.2.10:18080/readyz"})
    assert refused.status_code == 422, refused.text


def test_a_forged_registry_never_opens_the_reload_allowlist(engine, client):
    import json as _json

    from boss_engine.services import config_deploy

    world = _world(engine)
    pid = _setup(world, client, gateway={"mode": "none"}).json()["project_id"]
    reg = standin_gateway.registry_root(main.settings) / pid
    reg.mkdir(parents=True, exist_ok=True)
    for host, port in (("169.254.169.254", 80), ("0.0.0.0", 8080), ("192.0.2.7", 70000)):
        (reg / "staging.json").write_text(_json.dumps(
            {"project_id": pid, "environment": "staging", "host": host, "port": port}))
        url = f"http://{host}:{port}/-/reload"
        assert config_deploy.reload_problem(main.settings, None, url, None, pid), url
    # A private address recorded for ANOTHER project never counts for this one.
    (reg / "staging.json").write_text(_json.dumps(
        {"project_id": pid, "environment": "staging", "host": "192.0.2.7", "port": 18080}))
    assert config_deploy.reload_problem(main.settings, None, "http://192.0.2.7:18080/-/reload",
                                        None, world.project_a)
    # Nor is the sample folder a registry: nothing there is read as one.
    assert not (standin_gateway.root(main.settings) / pid / "staging" / "standin.json").exists()


def test_reset_waits_for_the_samples_runs(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    import uuid as _uuid

    world = _world(engine)
    pid = _setup(world, client, gateway={"mode": "none"}).json()["project_id"]
    with engine.begin() as db:
        wf = db.execute(text(
            "SELECT d.id, v.id FROM workflow_definitions d JOIN workflow_versions v "
            "ON v.workflow_definition_id = d.id WHERE d.project_id = :p AND d.workflow_key = "
            "'onboard_config_file' ORDER BY v.created_at DESC LIMIT 1"), {"p": pid}).one()
        db.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                        "workflow_version_id, actor, status) VALUES (:i, :p, :d, :v, 'test', 'running')"),
                   {"i": f"wfr_{_uuid.uuid4().hex[:12]}", "p": pid, "d": wf[0], "v": wf[1]})
    with world.acting_as(world.ctx(world.owner)):
        out = client.post(f"/v1/samples/{KEY}/reset", json={})
    assert out.status_code == 409 and out.json()["error"] == "runs_active", out.text


def test_connect_yours_refuses_loopback_and_says_only_answered_or_not(engine, client):
    world = _world(engine)
    job = _setup(world, client, gateway={"mode": "connect", "base_url": "http://127.0.0.1:9"}).json()
    gw = _rows(job)["gateway"]
    assert gw["state"] == "failed" and "loopback" in gw["error"].lower(), _said(job)
    with world.acting_as(world.ctx(world.owner)):
        again = client.post(f"/v1/samples/{KEY}/setup/rows/gateway/retry", json={
            "choice": "connect", "wait": True, "gateway": {"mode": "connect", "base_url": "http://192.0.2.1:9"}})
    row = _rows(again.json())["gateway"]
    assert row["state"] == "failed" and row["error"] == "Your gateway did not answer at http://192.0.2.1:9.", row


def test_at_boot_an_archived_samples_stand_in_is_forgotten(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    _free_or_skip(18080)
    _free_or_skip(18081)
    world = _world(engine)
    pid = _setup(world, client).json()["project_id"]
    standin_gateway.stop_all()
    with engine.begin() as db:
        db.execute(text("UPDATE projects SET archived_at = now() WHERE id = :p"), {"p": pid})
    started, _ = sample_projects.resume(engine, main.settings)
    assert started == 0
    assert not (standin_gateway.registry_root(main.settings) / pid).exists()
    assert not (standin_gateway.root(main.settings) / pid).exists()


# ── ids a sample route takes are confined (F2): another org's project, another org's setup ──

def test_another_orgs_project_is_refused_where_a_sample_route_takes_one(engine, client):
    world, other = _world(engine), _world(engine)
    with world.acting_as(world.ctx(world.owner)):
        mine = client.get("/v1/samples", params={"project_id": world.project_a})
        theirs = client.get("/v1/samples", params={"project_id": other.project_a})
        setup = client.post(f"/v1/samples/{KEY}/setup",
                            json={"project_id": other.project_a, "gateway": {"mode": "none"}})
    assert mine.status_code == 200, mine.text
    assert theirs.status_code in (403, 404), theirs.text
    assert setup.status_code in (403, 404), setup.text


def test_another_orgs_setup_id_is_never_theirs(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    world, other = _world(engine), _world(engine)
    first = _setup(world, client, setup_id="smp_shared_key_1", gateway={"mode": "none"}).json()
    assert first["id"] == "smp_shared_key_1"
    second = _setup(other, client, ctx=other.ctx(other.owner), setup_id="smp_shared_key_1",
                    gateway={"mode": "none"})
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["id"] != "smp_shared_key_1" and body["project_id"] != first["project_id"]
    # Each org reads only its own setup.
    assert _get(other, client, f"/v1/samples/{KEY}/setup", ctx=other.ctx(other.owner)).json()["project_id"] \
        == body["project_id"]
