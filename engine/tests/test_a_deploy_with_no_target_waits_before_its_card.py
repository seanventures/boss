"""NOBODY APPROVES A DEPLOY THAT CANNOT RUN (Demo video 2 practice run, wfr_1e86613cedad4cdcaa6d).

"Onboard a config file" waited ~10 hours for its tier-3 production card; two people approved;
then the promotion found no production config target, failed three times and deadlettered with
"create_config_target makes one." on the panel. These hold:

  * the run raises ONE environment blocker for the missing target when it STARTS;
  * the deploy step waits on it BEFORE its card: no decision, no attempt, the run says
    "Waiting on a production target for <app> · … Fix: Infra › Fleet › + Add › App target ›
    Config folder, or `boss targets add config …`" — never a tool's name;
  * adding the target clears the blocker and the card opens on the next pass;
  * a stale "no production config target" card is withdrawn once the target exists;
  * the first deploy makes its directory under an allowed root, never outside one;
  * the card says who can approve before anyone tries.
"""
from __future__ import annotations

import ast
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from boss_engine.services import config_deploy
from boss_engine.services import deploy_target_preflight as dtp
from boss_engine.services import environment_blockers as eb
from boss_engine.services import workflow_capability_runner as runner

from .test_workflow_capability_runner import Ctx, _publish, _start, _steps, eng, project  # noqa: F401

APP = "Northgate gateway config"
REPO = Path(__file__).resolve().parents[2]


def _target(c, project_id: str, environment: str) -> str:
    tid = f"deptgt_{uuid.uuid4().hex[:12]}"
    c.execute(text(
        "INSERT INTO deployment_targets (id, project_id, app_name, repo, environment, target_kind, "
        "target_ref, status, created_by) VALUES (:i, :p, :a, :r, :e, :k, :ref, 'active', 'test')"),
        {"i": tid, "p": project_id, "a": APP, "r": f"config:{APP}", "e": environment,
         "k": config_deploy.TARGET_KIND, "ref": f"local:/tmp/{tid}"})
    return tid


def _clear(eng, project_id):  # noqa: F811
    with eng.begin() as c:
        for e in eb.active(c):
            if (e.get("extra") or {}).get("project_id") == project_id:
                eb.resolve(c, e["key"], by="test teardown")


def _workflow(c, project_id: str):
    steps = [{"id": "production", "kind": "capability",
              "binding": {"capability": "config_deploy",
                          "inputs": {"environment": "production", "app_name": APP,
                                     "files": {"t.yaml": "a: 1\n"}}},
              "next": []}]
    _, ver = _publish(c, project_id, f"cfg_{uuid.uuid4().hex[:6]}", steps, "production")
    return _start(c, project_id, ver["id"], {"title": "Lumen Pay"})


def test_no_production_target_waits_before_the_card_then_goes_on(eng, project):  # noqa: F811
    try:
        with eng.begin() as c:
            _target(c, project, "staging")
            run = _workflow(c, project)
            # AT THE START: one blocker, named in plain words.
            mine = [e for e in eb.active(c) if (e.get("extra") or {}).get("project_id") == project]
            assert len(mine) == 1, mine
            entry = mine[0]
            assert entry["cause"] == eb.NO_DEPLOY_TARGET
            assert entry["headline"] == f"No production target for {APP}."
            assert "Infra › Fleet › + Add › App target › Config folder" in entry["fix"]
            assert f'boss targets add config --app "{APP}" --env production' in entry["fix"]

            runner.tick(c, Ctx(eng), project_id=project)
            st = _steps(c, run["id"])["production"]
            assert st["status"] == "ready", st
            decisions = c.execute(text("SELECT count(*) FROM decisions WHERE project_id = :p"),
                                  {"p": project}).scalar()
            assert decisions == 0, "no card for a deploy that cannot run"
            reason = c.execute(text("SELECT blocked_reason FROM workflow_runs WHERE id = :r"),
                               {"r": run["id"]}).scalar()
            assert reason.startswith(f"Waiting on a production target for {APP}"), reason
            assert "create_config_target" not in reason
            # A second pass holds it again without a second blocker or a card.
            runner.tick(c, Ctx(eng), project_id=project)
            assert len([e for e in eb.active(c)
                        if (e.get("extra") or {}).get("project_id") == project]) == 1

            # THE TARGET IS ADDED: the blocker clears and the card opens on the next pass.
            _target(c, project, "production")
            assert dtp.target_added(c, project) == [entry["key"]]
            assert not [e for e in eb.active(c) if e["key"] == entry["key"]]
            runner.tick(c, Ctx(eng), project_id=project)
            st = _steps(c, run["id"])["production"]
            assert st["status"] == "waiting", st
            assert c.execute(text("SELECT count(*) FROM decisions WHERE project_id = :p"),
                             {"p": project}).scalar() == 1
    finally:
        _clear(eng, project)


def test_the_watchers_probe_clears_it_too(eng, project):  # noqa: F811
    try:
        with eng.begin() as c:
            _target(c, project, "staging")
            run = _workflow(c, project)
            runner.tick(c, Ctx(eng), project_id=project)
            entry = next(e for e in eb.active(c) if (e.get("extra") or {}).get("project_id") == project)
            assert dtp.still_missing(c, entry)
            _target(c, project, "production")
            assert not dtp.still_missing(c, entry)
            # A run that ended needs nothing any more: its blocker is not missing for anyone.
            c.execute(text("DELETE FROM deployment_targets WHERE project_id = :p AND environment = "
                           "'production'"), {"p": project})
            c.execute(text("UPDATE workflow_runs SET status = 'cancelled' WHERE id = :r"),
                      {"r": run["id"]})
            assert not dtp.still_missing(c, entry)
    finally:
        _clear(eng, project)


def test_a_stale_no_target_card_is_withdrawn_once_the_target_exists(eng, project):  # noqa: F811
    cause = (f"{APP} has no production config target. Config targets here: {APP} (staging). "
             "create_config_target makes one.")
    with eng.begin() as c:
        did = f"dec_{uuid.uuid4().hex[:12]}"
        c.execute(text(
            "INSERT INTO decisions (id, project_id, question, recommendation, status) VALUES "
            "(:i, :p, :q, CAST(:r AS JSONB), 'pending')"),
            {"i": did, "p": project, "q": f"Workflow run · Lumen Pay: {cause}",
             "r": '{"action": "failure_owner.retry", "cause": ' + repr(cause).replace("'", '"') + "}"})
        assert dtp.withdraw_stale_cards(c, project) == [], "no production target yet: it stays"
        _target(c, project, "production")
        dtp.target_added(c, project)
        status, note = c.execute(text("SELECT status, resolution_note FROM decisions WHERE id = :i"),
                                 {"i": did}).one()
    assert status == "withdrawn" and "production target was added" in note


def test_the_first_deploy_makes_its_directory_only_under_an_allowed_root(tmp_path):
    root = tmp_path / "apps"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    target = root / "northgate" / "production" / "config" / "tenants"
    sh = config_deploy.LocalShell(str(target))
    roots = [str(root)]

    class S:
        config_deploy_roots = str(root)

    checked = config_deploy.check_target_directory(sh, S(), str(target))
    assert checked == {"ok": True, "state": "will_create"} and not target.exists()
    made = sh.run(config_deploy.ensure_dir_script(str(target), roots), write=True)
    assert made.ok and "BOSS_DIR_CREATED" in made.stdout and target.is_dir()
    assert oct(target.stat().st_mode & 0o777) == "0o755"
    again = sh.run(config_deploy.ensure_dir_script(str(target), roots), write=True)
    assert again.ok and "BOSS_DIR_EXISTS" in again.stdout
    # Never outside a root, even through a symlink planted under it.
    (root / "escape").symlink_to(outside)
    bad = sh.run(config_deploy.ensure_dir_script(str(root / "escape" / "x"), roots), write=True)
    assert bad.code == 8 and not (outside / "x").exists()
    words = config_deploy.dir_problem_words(str(root / "escape" / "x"), bad.code)
    assert "outside the allowed config roots" in words and "BOSS_PARENT" not in words


def test_no_tool_name_in_what_a_config_deploy_tells_a_person():
    tools = set(re.findall(r'reg\.tool\(\s*"(\w+)"',
                           (REPO / "engine/boss_engine/tools/builtin.py").read_text()))
    assert "create_config_target" in tools
    said: list[str] = []
    for path in ("engine/boss_engine/services/config_deploy.py",
                 "engine/boss_engine/services/deploy_target_preflight.py"):
        tree = ast.parse((REPO / path).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in (
                    "ConfigDeployError", "Blocker"):
                for arg in ast.walk(node):
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        said.append(arg.value)
    named = sorted({t for t in tools for s in said if re.search(rf"\b{t}\b", s)})
    assert not named, f"tool names in a person's words: {named}"


def test_the_card_says_who_can_approve_before_anyone_tries(monkeypatch):
    from boss_engine.identity import approvals
    from boss_engine.services import separation_of_duties as sod

    class _Point:
        def commit(self):
            pass

    class _Conn:
        def begin_nested(self):
            return _Point()

    monkeypatch.setattr(sod, "_org_of", lambda c, p: "org_1")
    monkeypatch.setattr(approvals, "waiver", lambda db, org: {"effective": False})
    monkeypatch.setattr(approvals, "recorded", lambda db, d: [])
    monkeypatch.setattr(approvals, "holders", lambda db, org: {"ceo": ["usr_a"], "cao": ["usr_b"]})
    monkeypatch.setattr(approvals, "_names", lambda db, ids: {"usr_a": "Ana Diaz", "usr_b": "Raj Patel"})
    monkeypatch.setattr(approvals, "_identities", lambda db, ids: {})
    monkeypatch.setattr(sod, "_requester_keys", lambda c, o, d: set())
    card = {"id": "dec_1", "project_id": "p", "status": "pending", "risk_tier": 3,
            "recommendation": {"capability": "promote_config", "environment": "production"}}
    got = sod.with_progress(_Conn(), sod.card_rule(card), card)
    assert got["approvers_words"] == ("Who can approve: the CEO or CAO seat (Ana Diaz, Raj Patel), "
                                      "not the requester")
    assert got["progress_words"] == "Needs 2 approvers (not the requester)"
    # A vacant seat says an Owner stands in.
    monkeypatch.setattr(approvals, "holders", lambda db, org: {})
    got = sod.with_progress(_Conn(), sod.card_rule(card), card)
    assert got["approvers_words"].startswith("Who can approve: an Owner (the CEO or CAO seat is vacant)")


def test_seat_rows_carry_the_email():
    src = (REPO / "engine/boss_engine/identity/approvals.py").read_text()
    body = src[src.index("def seat_rows"):src.index("def seat_vacant_tiers")]
    assert "u.email" in body and "identity_users" in body


@pytest.mark.parametrize("capability", sorted(dtp.CONFIG_STEPS))
def test_a_config_step_names_the_environment_it_needs(capability):
    step = {"id": "s", "kind": "capability", "binding": {"capability": capability, "inputs": {}}}
    assert capability in dtp.CHECKED and step["binding"]["capability"] in dtp.CHECKED


def test_who_can_approve_is_eligible_people_once_never_the_requester(monkeypatch):
    """Video 2: the list held the requester's alternate account and the same person twice."""
    from boss_engine.identity import approvals

    people = {"usr_req": ("req@example.com", "pat lee"), "usr_alt": ("req@example.com", "pat (alt)"),
              "usr_alt2": ("", "pat lee"), "usr_a": ("ana@example.com", "ana diaz"),
              "usr_a2": ("ana@example.com", "ana d."), "usr_b": ("", "raj patel")}
    monkeypatch.setattr(approvals, "_identities", lambda db, ids: {i: people[i] for i in ids if i in people})
    got = approvals.eligible_people(None, ["usr_req", "usr_alt", "usr_alt2", "usr_a", "usr_a2", "usr_b"],
                                    exclude={"usr_req"})
    assert got == ["usr_a", "usr_b"]
    assert approvals.eligible_people(None, ["usr_a", "usr_a"]) == ["usr_a"]


def test_the_card_and_the_refusal_use_the_eligible_list(monkeypatch):
    """Review of the video 2 fix: the card's list must drop the requester's alternate account,
    and the seat refusal must still build (it raised NameError when the call sat in the wrong
    function)."""
    from boss_engine.identity import approvals

    people = {"usr_req": ("req@example.com", "pat lee"), "usr_alt": ("req@example.com", "pat (alt)"),
              "usr_a": ("ana@example.com", "ana diaz"), "usr_a2": ("ana@example.com", "ana d.")}
    monkeypatch.setattr(approvals, "_identities", lambda db, ids: {i: people[i] for i in ids if i in people})
    monkeypatch.setattr(approvals, "waiver", lambda db, org: {"effective": False})
    monkeypatch.setattr(approvals, "holders",
                        lambda db, org: {"ceo": ["usr_alt", "usr_a"], "cao": ["usr_a2"]})
    monkeypatch.setattr(approvals, "_names", lambda db, ids: {i: people[i][1] for i in ids})
    card = approvals.who_may_approve(None, "org_1", 3, exclude={"usr_req"})
    assert card["holders"] == ["ana diaz"]
    refused = approvals.seat_refusal(None, "org_1", 3, ("ceo", "cao"))
    assert refused.code == "seat_required" and "ana diaz" in refused.message
