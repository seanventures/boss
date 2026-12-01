"""The acceptance console's routes (BOSSAPP-1224, BOSSAPP-1226): status codes under identity,
another project's ids answered 404, a waiver only from a signed-in person, with a reason."""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.identity.principal import PrincipalKind
from boss_engine.services import workflows
from boss_engine.services.acceptance import checks as acc_checks
from boss_engine.services.acceptance import ledger as acc_ledger

PR = "https://github.com/acme/gateway/pull/3"


def _seed(engine, pid: str) -> dict:
    build = f"crun_aroute_{uuid.uuid4().hex[:8]}"
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, pull_request_url, spec, "
            "finalize_ctx, state) VALUES (:id, :p, 'Gateway', 'completed', :pr, '{}'::jsonb, "
            "CAST(:fc AS JSONB), '{}'::jsonb)"),
            {"id": build, "p": pid, "pr": PR, "fc": json.dumps({"root_run_id": build})})
        d = workflows.create_definition(c, project_id=pid, workflow_key=f"wf_{uuid.uuid4().hex[:6]}",
                                        name="Delivery", description=None, actor="test",
                                        namespace="product")
        v = workflows.publish_version(c, project_id=pid, definition_id=d["id"], actor="test", spec={
            "entry_step": "n", "steps": [{"id": "n", "kind": "capability", "next": [],
                                          "binding": {"capability": "notify",
                                                      "inputs": {"message": "hi"}}}]})
        run = workflows.start_run(c, project_id=pid, actor="test", input_data={},
                                  dedupe_key=f"dk_{uuid.uuid4().hex[:10]}",
                                  workflow_version_id=v["id"], adopted={})
        check = acc_checks.record_check(
            c, project_id=pid, lineage_root_run_id=build, layer="step", mode="exercise",
            code_task_run_id=build, workflow_run_id=run["id"], pr_url=PR,
            commands=[{"id": "E1", "cmd": "make run", "kind": "exec", "exit": 2,
                       "stderr": "No rule to make target"}],
            record={"verdict": "not_met", "why": "1 missing", "counts": {"missing": 1},
                    "items": [{"id": "AC-1", "n": 1, "text": "make run boots it",
                               "status": "missing", "evidence": "E1 exit 2"}]})
        gap, _ = acc_ledger.upsert(c, project_id=pid, lineage=build, kind="acceptance_gap",
                                   severity="blocker", fingerprint="ac:AC-1",
                                   title="make run fails", contract_item_id="AC-1",
                                   stage="acceptance_step", check_id=check["id"], pr_url=PR)
    return {"build": build, "run": run["id"], "check": check["id"], "gap": gap["id"]}


@pytest.fixture()
def world(engine):
    w = IdentityWorld.create(engine)
    owner = w.person("acceptance owner")
    w.bind(owner, "owner", project=w.project_a)
    foreign = w.person("acceptance foreign owner")
    w.bind(foreign, "owner", project=w.project_b)
    viewer = w.person("acceptance viewer")
    w.bind(viewer, "viewer", project=w.project_a)
    return w, owner, foreign, viewer, _seed(engine, w.project_a)


def test_reads_answer_the_owner_and_hide_from_another_project(client, world):
    w, owner, foreign, _, ids = world
    reads = [f"/v1/workflow-runs/{ids['run']}/acceptance", f"/v1/acceptance-checks/{ids['check']}",
             f"/v1/findings/{ids['gap']}"]
    with w.acting_as(w.ctx(owner)):
        for path in reads:
            got = client.get(path)
            assert got.status_code == 200, (path, got.text)
        view = client.get(reads[0]).json()
        assert view["check"]["id"] == ids["check"] and view["flow"][2]["detail"] == "not accepted"
        cmd = client.get(reads[1], params={"command": "E1"}).json()["command"]
        assert cmd["stderr"] == "No rule to make target"
        assert client.get(reads[1], params={"command": "E9"}).status_code == 404
        page = client.get(f"/v1/projects/{w.project_a}/findings").json()
        assert page["counts"]["open"] == 1 and page["items"][0]["id"] == ids["gap"]
        assert client.get(f"/v1/projects/{w.project_a}/findings",
                          params={"status": "fixed"}).json()["items"] == []
    with w.acting_as(w.ctx(foreign)):
        for path in reads:
            assert client.get(path).status_code == 404, path
        assert client.get(f"/v1/projects/{w.project_a}/findings").status_code in (403, 404)


def test_a_waiver_is_a_persons_word_with_a_reason(client, engine, world):
    w, owner, _, viewer, ids = world
    path = f"/v1/findings/{ids['gap']}"
    machine = w.principal("acceptance machine", kind=PrincipalKind.SERVICE_ACCOUNT)
    w.bind(machine, "owner", project=w.project_a)
    with w.acting_as(w.ctx(machine)):
        assert client.patch(path, json={"status": "waived", "reason": "x"}).status_code == 403
    with w.acting_as(w.ctx(viewer)):
        assert client.patch(path, json={"status": "waived", "reason": "x"}).status_code == 403
    with w.acting_as(w.ctx(owner)):
        assert client.patch(path, json={"status": "waived"}).status_code == 422
        assert client.patch(path, json={"status": "closed", "reason": "x"}).status_code == 422
        ok = client.patch(path, json={"status": "waived", "reason": "Covered by the mesh"})
        assert ok.status_code == 200, ok.text
        assert ok.json()["finding"]["status"] == "waived"
        assert ok.json()["finding"]["waived_by"] == owner.id
        assert client.patch(path, json={"status": "waived", "reason": "y"}).status_code == 409
        back = client.patch(path, json={"status": "open"})
        assert back.status_code == 200 and back.json()["finding"]["status"] == "open"
    with engine.begin() as c:
        n = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p "
                           "AND event_type = 'finding.waived'"), {"p": w.project_a}).scalar()
    assert n == 1


def test_file_check_again_and_send_back_answer_in_words(client, world):
    w, owner, foreign, _, ids = world
    with w.acting_as(w.ctx(owner)):
        filed = client.post(f"/v1/findings/{ids['gap']}/file")
        assert filed.status_code == 200, filed.text
        assert filed.json()["mode"] == "boss_work_items_only"
        many = client.post(f"/v1/projects/{w.project_a}/findings/file-open", json={"pr": PR})
        assert many.status_code == 200 and many.json()["mode"] == "boss_work_items_only"
        again = client.post(f"/v1/workflow-runs/{ids['run']}/acceptance/recheck")
        assert again.status_code == 200, again.text
        assert again.json()["existing"] is False
        assert client.post(f"/v1/workflow-runs/{ids['run']}/acceptance/recheck"
                           ).json()["existing"] is True
        assert client.post("/v1/decisions/dec_nope/acceptance/send-back").status_code == 404
    with w.acting_as(w.ctx(foreign)):
        assert client.post(f"/v1/findings/{ids['gap']}/file").status_code == 404
        assert client.post(f"/v1/workflow-runs/{ids['run']}/acceptance/recheck"
                           ).status_code == 404
