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
import uuid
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
    # RE-WALK S-3: wireframe H's fifth card, "Coming soon", kept out of `items` and never set up.
    assert [c["key"] for c in body["soon"]] == ["regulatory"]
    with world.acting_as(world.ctx(world.owner)):
        soon = client.post("/v1/samples/regulatory/setup", json={"wait": True})
    assert soon.status_code == 404 and soon.json()["error"] == "unknown_sample", soon.text


def test_connect_yours_refuses_loopback_at_the_preflight(engine, client, tmp_path, monkeypatch):
    """RE-WALK N-9: `http://127.0.0.1:8080` passed Use this gateway (plan.ok true, no warning)
    and was refused only after the step-up. The preflight asks the setup's own classifier."""
    folder = tmp_path / "gw" / "tenants"
    folder.mkdir(parents=True)
    monkeypatch.setattr(main.settings, "config_deploy_roots", str(tmp_path / "gw"))
    world = _world(engine)
    with world.acting_as(world.ctx(world.owner)):
        loop = client.get(f"/v1/samples/{KEY}/connect-options",
                          params={"base_url": "http://127.0.0.1:8080", "directory": str(folder)})
        fine = client.get(f"/v1/samples/{KEY}/connect-options",
                          params={"base_url": "http://192.0.2.40:8080", "directory": str(folder)})
    assert loop.status_code == 200, loop.text
    plan = loop.json()["plan"]
    assert plan["ok"] is False and "loopback" in plan["problems"][0].lower(), plan
    assert fine.json()["plan"]["ok"] is True, fine.text


def test_setup_refuses_the_gateway_the_preflight_refused_before_anything_exists(engine, client):
    """RE-WALK 2 N-9: Set up sample posted the loopback gateway the preflight had refused. The
    setup refuses it too (422 gateway_refused, the preflight's own words), and no project and no
    job is made. Authorization stays first: the route's project:create is checked before it."""
    world = _world(engine)
    with engine.connect() as db:
        before = db.execute(text("SELECT count(*) FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
                                 "WHERE w.org_id = :o"), {"o": world.org}).scalar()
    refused = _setup(world, client, gateway={"mode": "connect", "base_url": "http://127.0.0.1:8080",
                                             "directory": "/srv/tenants"})
    assert refused.status_code == 422, refused.text
    body = refused.json()
    body = body.get("detail", body)
    assert body["error"] == "gateway_refused" and "loopback" in body["message"].lower(), body
    assert "retry the step" not in body["message"]
    with engine.connect() as db:
        after = db.execute(text("SELECT count(*) FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
                                "WHERE w.org_id = :o"), {"o": world.org}).scalar()
    assert after == before
    # Without project:create the answer is the refusal of authority, never the gateway's words.
    nobody = world.person(f"smp-nobody-{uuid.uuid4().hex[:6]}")
    denied = _setup(world, client, ctx=world.ctx(nobody),
                    gateway={"mode": "connect", "base_url": "http://127.0.0.1:8080", "directory": "/srv/tenants"})
    assert denied.status_code == 403, denied.text
    assert "loopback" not in denied.text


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
    import uuid as _uuid

    world = _world(engine)
    # No stand-in (no port this test does not own) and its own dedupe keys: nothing here
    # depends on what other rows or processes the database or the machine hold.
    job = _setup(world, client, gateway={"mode": "none"}).json()
    assert job["state"] == "done", _said(job)
    pid = job["project_id"]
    key_bad, key_elsewhere = (f"try-{_uuid.uuid4().hex}" for _ in range(2))
    with world.acting_as(world.ctx(world.owner)):
        started = _start(client, {
            "project_id": pid, "workflow_key": "onboard_config_file",
            "sample_input": "partner-bad", "dedupe_key": key_bad})
        # ON ANOTHER PROJECT the partner's file is refused, in words.
        elsewhere = client.post("/v1/delivery-workflows/start", json={
            "project_id": world.project_a, "workflow_key": "onboard_config_file",
            "sample_input": "partner-bad", "dedupe_key": key_elsewhere})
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
                "sample_input": "partner-bad", "dedupe_key": key_bad, "start_anyway": missing})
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
        # A port in BOSS's stand-in range, held on the address the stand-in binds (this_host).
        busy = next(p for p in range(18500, 18999) if standin_gateway.port_free(p))
        holder.bind(("127.0.0.1", busy))
        holder.listen(1)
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


def test_connect_yours_refuses_loopback_and_says_only_answered_or_not(engine, client, tmp_path,
                                                                    monkeypatch):
    folder = tmp_path / "gw" / "tenants"
    folder.mkdir(parents=True)
    monkeypatch.setattr(main.settings, "config_deploy_roots", str(tmp_path / "gw"))
    world = _world(engine)
    # No folder: said before anything is probed.
    nofolder = _setup(world, client, gateway={"mode": "connect", "base_url": "http://192.0.2.1:9"}).json()
    assert "tenant files" in _rows(nofolder)["gateway"]["error"], _said(nofolder)
    with world.acting_as(world.ctx(world.owner)):
        loop = client.post(f"/v1/samples/{KEY}/setup/rows/gateway/retry", json={
            "choice": "connect", "wait": True,
            "gateway": {"mode": "connect", "base_url": "http://127.0.0.1:9", "directory": str(folder)}})
        gw = _rows(loop.json())["gateway"]
        assert gw["state"] == "failed" and "loopback" in gw["error"].lower(), gw
        again = client.post(f"/v1/samples/{KEY}/setup/rows/gateway/retry", json={
            "choice": "connect", "wait": True,
            "gateway": {"mode": "connect", "base_url": "http://192.0.2.1:9", "directory": str(folder)}})
    row = _rows(again.json())["gateway"]
    assert row["state"] == "failed" and row["error"] == "Your gateway at http://192.0.2.1:9 did not answer.", row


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


# ── security review 2 of #485: B1 symlinks, B2 pinned probe, B3 Connect yours works ─────────

def test_a_symlinked_sample_folder_is_never_followed(engine, client, tmp_path):
    """B1: a sample folder that is a symlink (to another project's folder, to /etc) is refused
    at plan and at apply's resolved-path check, the stand-in will not serve it, and Reset never
    touches what it points at."""
    import os
    import shutil

    from boss_engine.services import config_deploy

    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    _free_or_skip(18080)
    _free_or_skip(18081)
    world = _world(engine)
    pid = _setup(world, client).json()["project_id"]
    standin_gateway.stop_all()
    tenants = standin_gateway.tenants_dir(main.settings, pid, "staging")
    with engine.begin() as c:
        canonical, _ = config_deploy._sample_dir(c, main.settings, pid, str(tenants), None)  # noqa: SLF001
    assert canonical == str(tenants)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.yaml").write_text("not the sample's\n")
    shutil.rmtree(tenants)
    os.symlink(outside, tenants)
    with engine.begin() as c:
        assert config_deploy._sample_dir(c, main.settings, pid, str(tenants), None) == (None, None)  # noqa: SLF001
        row = c.execute(text("SELECT * FROM deployment_targets WHERE project_id = :p AND "
                             "environment = 'staging'"), {"p": pid}).mappings().one()
        assert config_deploy.plan_problem(c, pid, config_deploy.read_target(dict(row)), main.settings)
    # Apply's check of the RESOLVED path (what the machine says the folder is): refused.
    assert config_deploy.root_problem(main.settings, os.path.realpath(tenants), canonical)
    with pytest.raises(RuntimeError):
        standin_gateway.start(main.settings, pid, "staging")
    with world.acting_as(world.ctx(world.owner)):
        out = client.post(f"/v1/samples/{KEY}/reset", json={})
    assert out.status_code == 200, out.text
    assert (outside / "keep.yaml").read_text() == "not the sample's\n"


class _Gateway:
    """A gateway answering on loopback that tests reach through a PINNED name (the probe's
    resolver and dialer are patched; the probe itself refuses loopback names)."""

    def __init__(self, *, redirect: bool = False):
        import http.server
        import threading

        gw = self
        self.requests: list[str] = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                gw.requests.append(self.path)
                if redirect:
                    self.send_response(302)
                    self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                    self.end_headers()
                    return
                self.send_response(200 if self.path in ("/readyz", "/healthz") else 404)
                self.end_headers()

            def do_POST(self):  # noqa: N802
                gw.requests.append("POST " + self.path)
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()


def _pin(monkeypatch, gw: "_Gateway", answers):
    """`gw.example` resolves to `answers` (one list per lookup); every dial goes to the gateway."""
    import socket as _socket

    from boss_engine.identity import http as safe_http

    lookups: list[str] = []
    dialed: list[str] = []

    def resolve(host, port):
        lookups.append(host)
        return list(answers[min(len(lookups), len(answers)) - 1])

    def dial(scheme, host, ip, port, timeout):
        dialed.append(ip)
        return _socket.create_connection(("127.0.0.1", gw.port), timeout=timeout)

    monkeypatch.setattr(safe_http, "_resolve", resolve)
    monkeypatch.setattr(safe_http, "_open_connection", dial)
    return lookups, dialed


def test_the_connect_probe_never_follows_a_redirect(monkeypatch):
    gw = _Gateway(redirect=True)
    try:
        _pin(monkeypatch, gw, [["192.0.2.50"]])
        why, status = sample_projects.pinned_probe(f"http://gw.example:{gw.port}/readyz")
        assert why is None and status == 302
        assert gw.requests == ["/readyz"]          # one request; the metadata URL never asked
    finally:
        gw.stop()


@pytest.mark.parametrize("address", ["169.254.169.254", "::ffff:169.254.169.254", "100.64.1.1",
                                     "0.0.0.0", "127.0.0.1"])
def test_the_connect_probe_refuses_metadata_mapped_shared_and_loopback(monkeypatch, address):
    gw = _Gateway()
    try:
        _, dialed = _pin(monkeypatch, gw, [[address]])
        why, status = sample_projects.pinned_probe(f"http://gw.example:{gw.port}/readyz")
        assert why and status is None and dialed == [] and gw.requests == []
    finally:
        gw.stop()


def test_the_connect_probe_is_pinned_against_dns_rebinding(monkeypatch):
    gw = _Gateway()
    try:
        lookups, dialed = _pin(monkeypatch, gw, [["192.0.2.50"], ["169.254.169.254"]])
        why, status = sample_projects.pinned_probe(f"http://gw.example:{gw.port}/readyz")
        assert why is None and status == 200
        assert lookups == ["gw.example"] and dialed == ["192.0.2.50"]
    finally:
        gw.stop()


def test_connect_yours_makes_targets_deploys_land_in(engine, client, tmp_path, monkeypatch):
    """B3: the person's gateway, a folder the install mounted for config targets, and a reload
    URL. Until the URL is allowed the row says the exact .env line; once it is, the gateway and
    targets rows are done and the targets deploy into the person's folder."""
    from boss_engine.services import config_deploy

    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    gw = _Gateway()
    try:
        _pin(monkeypatch, gw, [["192.0.2.50"]])
        mounted = tmp_path / "gateway-config"
        (mounted / "tenants").mkdir(parents=True)
        monkeypatch.setattr(main.settings, "config_deploy_roots", str(mounted))
        base = f"http://gw.example:{gw.port}"
        choice = {"mode": "connect", "base_url": base, "reload_path": "/-/reload",
                  "health_path": "/readyz", "directory": str(mounted / "tenants")}
        world = _world(engine)
        # BEFORE SAVING: the form's check says the line to add.
        with world.acting_as(world.ctx(world.owner)):
            seen = client.get(f"/v1/samples/{KEY}/connect-options", params={
                k: v for k, v in choice.items() if k != "mode"})
        assert seen.status_code == 200, seen.text
        plan = seen.json()["plan"]
        assert plan["reload"]["ok"] is False
        assert plan["reload"]["line"] == f"BOSS_CONFIG_RELOAD_URLS={base}/-/reload"
        assert str(mounted) in seen.json()["folders"]
        first = _setup(world, client, gateway=choice).json()
        rows = _rows(first)
        assert rows["gateway"]["state"] == "failed"
        assert f"BOSS_CONFIG_RELOAD_URLS={base}/-/reload" in rows["gateway"]["error"]
        # The operator adds the line; Check again.
        monkeypatch.setattr(main.settings, "config_reload_urls", f"{base}/-/reload")
        with world.acting_as(world.ctx(world.owner)):
            again = client.post(f"/v1/samples/{KEY}/setup/rows/gateway/retry",
                                json={"choice": "retry", "wait": True})
        rows = _rows(again.json())
        assert rows["gateway"]["state"] == "done" and rows["targets"]["state"] == "done", _said(again.json())
        pid = again.json()["project_id"]
        with engine.begin() as c:
            for env in ("staging", "production"):
                row = c.execute(text("SELECT * FROM deployment_targets WHERE project_id = :p AND "
                                     "environment = :e"), {"p": pid, "e": env}).mappings().one()
                cfg = config_deploy.read_target(dict(row))
                assert cfg.directory == str(mounted / "tenants") and cfg.transport == "local"
                assert cfg.reload_url == f"{base}/-/reload" and cfg.health_url == f"{base}/readyz"
                # A deploy to it is planned into the person's folder: nothing refuses it.
                assert config_deploy.plan_problem(c, pid, cfg, main.settings) is None
        assert "/readyz" in gw.requests
    finally:
        gw.stop()


def test_a_sample_the_caller_cannot_read_is_not_described(engine, client):
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    world = _world(engine)
    _setup(world, client, gateway={"mode": "none"})
    # Someone who may read the gallery (template:read) but not the sample project.
    reader = world.person("sample-gallery-reader")
    world.bind(reader, world.custom_role("gallery_only", ("template:read",)))
    with world.acting_as(world.ctx(reader)):
        got = client.get("/v1/samples")
    assert got.status_code == 200, got.text
    listed = {i["key"]: i for i in got.json()["items"]}
    assert listed[KEY]["existing"] is None and listed[KEY]["setup"] is None
    with world.acting_as(world.ctx(world.owner)):
        mine = {i["key"]: i for i in client.get("/v1/samples").json()["items"]}
    assert mine[KEY]["existing"]["project_id"]


def test_a_retry_port_is_bosss_own_range(engine, client):
    world = _world(engine)
    with world.acting_as(world.ctx(world.owner)):
        out = client.post(f"/v1/samples/{KEY}/setup/rows/gateway/retry",
                          json={"choice": "port", "port": 17999})
    assert out.status_code == 422, out.text


def test_finished_setups_are_not_kept_forever():
    from boss_engine.services.sample_projects import Job, _evict, _JOBS, _JOBS_GUARD, MAX_JOBS

    with _JOBS_GUARD:
        for n in range(MAX_JOBS + 30):
            _JOBS[f"old_{n}"] = Job(id=f"old_{n}", key=KEY, org_id="org_x", actor="t",
                                    principal_id=None, rows=[], state="done",
                                    started_at=f"2026-01-01T00:00:{n:05d}")
        _evict()
        assert len(_JOBS) <= MAX_JOBS


# ── re-review of #485: R1 a symlinked root, R2 IPv6 metadata, connect-options for a Viewer ──

def test_a_symlinked_sample_root_is_refused_everywhere(tmp_path, monkeypatch):
    """R1: <artifacts>/sample-gateways planted as a symlink: nothing reads, writes or deletes
    through it — not forget, start, reset_files nor project_sample_dir."""
    import os

    elsewhere = tmp_path / "elsewhere"
    victim = elsewhere / "victim-project" / "staging" / "tenants"
    victim.mkdir(parents=True)
    (victim / "keep.yaml").write_text("not BOSS's\n")
    planted = tmp_path / "artifacts" / "sample-gateways"
    planted.parent.mkdir()
    os.symlink(elsewhere, planted)
    monkeypatch.setattr(standin_gateway, "root", lambda settings=None: planted)

    class _NoDb:
        def execute(self, *a, **k):
            raise AssertionError("a symlinked root is refused before any lookup")

    assert standin_gateway.canonical_root(main.settings) is None
    with pytest.raises(RuntimeError):
        standin_gateway.start(main.settings, "victim-project", "staging", port=18555)
    assert standin_gateway.reset_files(main.settings, "victim-project") == []
    assert standin_gateway.project_sample_dir(_NoDb(), main.settings, "victim-project",
                                              str(victim)) is None
    standin_gateway.forget(main.settings, "victim-project")
    assert (victim / "keep.yaml").read_text() == "not BOSS's\n"
    assert os.path.islink(planted)


@pytest.mark.parametrize("address", [
    "fd00:ec2::254",                          # AWS IMDS over IPv6
    "2002:a9fe:a9fe::1",                      # 6to4 carrying 169.254.169.254
    "2001:0:a9fe:a9fe::1",                    # Teredo server 169.254.169.254
    "2001:0:4136:e378:8000:63bf:5601:5601",   # Teredo client 169.254.169.254
])
def test_ipv6_ways_to_the_metadata_service_are_refused(monkeypatch, address):
    gw = _Gateway()
    try:
        _, dialed = _pin(monkeypatch, gw, [[address]])
        why, status = sample_projects.pinned_probe(f"http://gw.example:{gw.port}/readyz")
        assert why and status is None and dialed == []
    finally:
        gw.stop()


def test_a_viewer_sees_no_deploy_roots_or_host_addresses(engine, client):
    world = _world(engine)
    viewer = world.person("sample-connect-viewer")
    world.bind(viewer, world.custom_role("gallery_viewer", ("template:read", "project:read")))
    with world.acting_as(world.ctx(viewer)):
        out = client.get(f"/v1/samples/{KEY}/connect-options",
                         params={"base_url": "http://192.0.2.9", "directory": "/srv/x"})
    assert out.status_code == 403, out.text
    assert "folders" not in out.text and "hosts" not in out.text
    with world.acting_as(world.ctx(world.owner)):
        mine = client.get(f"/v1/samples/{KEY}/connect-options")
        other = client.get(f"/v1/samples/{KEY}/connect-options", params={"project_id": world.project_a})
    assert mine.status_code == 200 and "folders" in mine.json(), mine.text
    # Only the sample's own project is asked about, never another one.
    assert other.status_code == 422 and other.json()["error"] == "not_this_sample", other.text


# ── UI walk of #485 (merge wave): S-2 Connect yours for an Admin, S-5 the seats opt-out ─────────

def test_an_org_admin_may_connect_without_a_fresh_step_up(engine, client):
    """S-2: an Admin's session that had not just stepped up was refused 403 "needs
    deployment_target:manage". The Admin role holds it org-wide; the step-up flag was read as a
    missing permission on a READ. The read is the role's; the write still asks for step-up."""
    world = _world(engine)
    admin = world.person("sample-connect-admin")
    world.bind(admin, "admin")
    for fresh in (True, False):
        with world.acting_as(world.ctx(admin, mfa=fresh)):
            got = client.get(f"/v1/samples/{KEY}/connect-options",
                             params={"base_url": "http://192.0.2.9", "directory": "/srv/x"})
        assert got.status_code == 200, (fresh, got.text)
        assert "folders" in got.json() and "plan" in got.json(), got.text
    # Setting up (the write) is NOT eased: without a fresh step-up it asks for one.
    with world.acting_as(world.ctx(admin, mfa=False)):
        write = client.post(f"/v1/samples/{KEY}/setup", json={"gateway": {"mode": "none"}})
    assert write.status_code == 401 and write.json().get("error") == "step_up_required", write.text


def test_the_role_only_check_is_for_reads_only():
    """`_holds_for_read` answers by role only on a GET; any other method is refused outright,
    before the PDP is even asked (a write checks the permission itself, fresh step-up included)."""
    asked = []

    class _Ctx:
        auth = object()

        def check(self, permission, project_id):
            asked.append(permission)

    for method in ("POST", "PUT", "PATCH", "DELETE", ""):
        assert sample_projects._holds_for_read(_Ctx(), "deployment_target:manage", None,  # noqa: SLF001
                                               method=method) is False
    assert asked == []
    assert sample_projects._holds_for_read(_Ctx(), "deployment_target:manage", None,  # noqa: SLF001
                                           method="GET") is True


def test_connect_yours_is_org_wide_before_the_project_and_says_who(engine, client):
    """Before the sample project exists the check is org-wide: an Admin of ONE other project
    is refused, and the refusal names who can (the console shows it on the disabled form)."""
    world = _world(engine)
    local = world.person("sample-project-admin")
    world.bind(local, "admin", project=world.project_a)
    world.bind(local, world.custom_role("gallery_reader", ("template:read",)))   # sees the gallery
    with world.acting_as(world.ctx(local)):
        got = client.get(f"/v1/samples/{KEY}/connect-options")
    assert got.status_code == 403, got.text
    body = got.json()
    assert body["permission"] == "deployment_target:manage"
    assert body["who"] == sample_projects.CONNECT_WHO and "Owner or Admin" in body["message"]
    assert "folders" not in got.text and "hosts" not in got.text
    # An API key (no session) never reads it on the role alone: its step-up stays a no.
    key = world.key_ctx(world.owner, ("template:read", "deployment_target:manage"))
    with world.acting_as(key):
        keyed = client.get(f"/v1/samples/{KEY}/connect-options")
    assert keyed.status_code == 403, keyed.text


def test_the_person_may_leave_the_orgs_approval_seats_alone(engine, client):
    """S-5: the seats row is an org-wide change; "keep" leaves every seat as it is."""
    if not local_repo.git_available():
        pytest.skip("git is not installed here")
    world = _world(engine)
    with engine.begin() as db:   # vacant seats: "me" would name the person
        db.execute(text("DELETE FROM identity_approval_seats WHERE org_id = :o"), {"o": world.org})
    job = _setup(world, client, gateway={"mode": "none"}, approvers="keep")
    assert job.status_code == 200, job.text
    rows = _rows(job.json())
    assert rows["approvers"]["state"] == "skipped" and "left as they are" in rows["approvers"]["line"]
    assert job.json()["state"] == "done", _said(job.json())
    with engine.connect() as db:
        seats = db.execute(text("SELECT count(*) FROM identity_approval_seats WHERE org_id = :o"),
                           {"o": world.org}).scalar()
    assert seats == 0
    with world.acting_as(world.ctx(world.owner)):
        bad = client.post(f"/v1/samples/{KEY}/setup", json={"approvers": "everyone"})
    assert bad.status_code == 422, bad.text
