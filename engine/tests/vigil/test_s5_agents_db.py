"""Operation Vigil S5's agents through BOSS's real agent path, on a real database (runs under
~/boss-ops/testdb.sh): the Vigil role is made in the Operations project and holds vigil.read; the
agent step runs PINNED to the engine and model from Vigil settings, whatever the project's
routing says; the answer, tokens and cost come back; the run, its route and its ledger row are
recorded. Every model is the scripted conformance engine — no real model is called.

THE CODEX CONTRACT. The customer runs root cause on Codex with a chosen model. The test pins the
root-cause agent to ``codex`` + a model and checks that BOSS's router asked for exactly that
engine and model and that the turn went through ``model_routing.adapter_for`` (the harness
boundary that builds the Codex CLI adapter); the conformance engine stands in for the Codex
binary at that boundary so no CLI or account is needed.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings


@pytest.fixture()
def pg():
    from tests._obs_seed import pg_engine

    return pg_engine()


@pytest.fixture()
def ops(pg, monkeypatch):
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    from boss_engine.vigil import operations

    oid = f"org_s5_{uuid.uuid4().hex[:8]}"
    with pg.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'Vigil S5')"), {"o": oid})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'S5')"),
                  {"w": f"ws_{oid}", "o": oid})
        pid = operations.ensure(c, get_settings(), oid, actor="test")["project_id"]
    return oid, pid


def _work(pg) -> int:
    """Execute every queued agent.run job, as the worker does."""
    from boss_engine.services import agent_run_worker
    from boss_engine.services.jobs import JobLeaseService

    jobs = JobLeaseService(get_settings())
    n = 0
    for _ in range(100):
        with pg.begin() as c:
            job = jobs.claim_job(c, "w_vigil_db", ["agent.run"], 120)
        if not job:
            return n
        result = agent_run_worker.execute(pg, get_settings(), kind=job["kind"], job_id=job["id"],
                                         run_id=job["payload"]["run_id"], worker_id="w_vigil_db",
                                         lease_token=job["lease_token"])
        if not result.get("job_deferred"):          # as the worker finishes its job
            with pg.begin() as c:
                jobs.complete(c, "w_vigil_db", job["id"], job["lease_token"], result)
        n += 1
    return n


def _job(pg, pid, got):
    from boss_engine.vigil import skills as hs

    assert got["status"] == "running" and got["job_id"], got
    _work(pg)
    with pg.begin() as c:
        return hs.job_status(c, pid, got["job_id"])


def _facts():
    return {"finding": {"id": "f1", "signal": "rps", "region": "eu-west-1"},
            "checks": [{"check": "requery", "result": "agree"},
                       {"check": "baseline", "result": "agree"},
                       {"check": "changepoint", "result": "disagree"}]}


def test_a_vigil_agent_runs_through_the_agent_step_pinned_to_its_engine(pg, ops):
    from boss_engine.vigil import agents

    oid, pid = ops
    with pg.begin() as c:
        ans = agents.run_agent(c, get_settings(), pid, role="validator", engine="scripted",
                               model="scripted-v1", ask="VALIDATOR. Decide this finding.",
                               facts=_facts(), produces=["verdict", "reason"],
                               ref={"workflow_run_id": "", "step_id": "validate"})
    assert ans.fields["verdict"] == "confirmed", ans.summary
    assert ans.engine == "scripted" and ans.agent_run_id.startswith("arun")
    assert ans.tokens > 0 and ans.cost_usd == 0.0
    with pg.begin() as c:
        role = c.execute(text("SELECT role_key FROM roles WHERE project_id = :p AND role_key = "
                              "'vigil_validator'"), {"p": pid}).scalar()
        held = set(c.execute(text("SELECT skill_id FROM role_skills WHERE project_id = :p AND "
                                  "role_key = 'vigil_validator'"), {"p": pid}).scalars())
        run = c.execute(text("SELECT status, finalize_ctx FROM agent_runs WHERE id = :r"),
                        {"r": ans.agent_run_id}).mappings().one()
    assert role == "vigil_validator" and "vigil.read" in held
    # The engine contract's reasoning effort rides the pin on every engine (v1.5.2).
    assert run["finalize_ctx"]["agent_step"]["engine_pin"] == {"engine": "scripted",
                                                               "model": "scripted-v1",
                                                               "reasoning_effort": "high"}
    assert "vigil.read" in run["finalize_ctx"]["agent_step"]["skill_ids"]


def test_root_cause_on_codex_with_a_chosen_model_routes_through_the_harness(pg, ops,
                                                                            monkeypatch):
    from boss_engine.services import model_routing, scripted_engine
    from boss_engine.vigil import agents

    oid, pid = ops
    built = []
    real = model_routing.adapter_for

    def adapter_for(choice, connection, settings, project_id, *, model=None):
        built.append((choice.engine, model))
        if choice.engine == "codex":
            # The conformance engine stands in for the Codex CLI at the harness boundary.
            return scripted_engine.ScriptedChatAdapter()
        return real(choice, connection, settings, project_id, model=model)

    monkeypatch.setattr(model_routing, "adapter_for", adapter_for)
    # The adapter is replaced above, so no real model can be reached; the opt-in only lets the
    # pytest guard accept the engine NAME codex for this routing check.
    monkeypatch.setenv("BOSS_VIGIL_TESTS_REAL_ENGINE", "1")
    facts = {"problem": {"id": "p1", "title": "checkout 5xx", "services": ["checkout-api"],
                         "regions": ["eu-central-1"], "start": "t0"},
             "changes": [{"kind": "deploy", "title": "checkout r42", "ref": "dep_1"}]}
    with pg.begin() as c:
        ans = agents.run_agent(c, get_settings(), pid, role="root_cause", engine="codex",
                               model="gpt-5-codex", ask="ROOT CAUSE. Find it.", facts=facts,
                               produces=["cause", "first_failure", "impact"])
    assert ("codex", "gpt-5-codex") in built, built
    assert ans.fields["cause"] == "deploy checkout r42"
    with pg.begin() as c:
        routes = c.execute(text("SELECT engine, model FROM model_routes WHERE project_id = :p "
                                "ORDER BY created_at DESC LIMIT 5"), {"p": pid}).all() \
            if c.execute(text("SELECT to_regclass('model_routes')")).scalar() else []
    if routes:
        assert ("codex", "gpt-5-codex") in [tuple(r) for r in routes]


def test_the_skill_author_drafts_a_health_skill_proposed_as_a_diff(pg, ops):
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    with pg.begin() as c:
        from boss_engine.vigil import settings_store

        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        job = hs.draft_with_boss(c, get_settings(), oid, actor="person:test",
                                 brief="Draft the edge's health model.", name="edge fleet",
                                 services=["nginx-edge"])
    done = _job(pg, pid, job)
    assert done["status"] == "proposed", done
    got = done["proposal"]
    assert got["status"] == "pending" and got["skill_key"] == "health_edge_fleet"
    assert got["review"]["by"].startswith("agent:vigil_skill_author")
    with pg.begin() as c:
        assert hs.list_skills(c, pid) == []           # nothing is live before a person approves
        d = c.execute(text("SELECT status FROM decisions WHERE id = :d"),
                      {"d": got["decision_id"]}).scalar()
    assert d in ("pending", "open", "waiting")


def test_a_skill_with_a_credential_never_reaches_an_agent(pg, ops, monkeypatch):
    from boss_engine.vigil import agents
    from boss_engine.vigil import skills as hs

    oid, _pid = ops
    called = []
    monkeypatch.setattr(agents, "run_agent", lambda *a, **k: called.append(1))
    text_ = hs.demo_skill_text().replace("mcp_server: k8s-readonly}",
                                         "mcp_server: k8s-readonly, password: hunter2}", 1)
    with pg.begin() as c, pytest.raises(hs.SkillError) as refused:
        hs.import_text(c, get_settings(), oid, actor="person:test", text=text_)
    assert "credential" in str(refused.value) and called == []


def test_a_repo_sourced_health_skill_update_goes_through_the_agent_and_a_person(pg, ops):
    """From a repo and on every upstream sync: the skill-author agent normalises it, BOSS
    validates it, and it waits as a diff — even with auto-update on."""
    from boss_engine.services import skill_sources as ss
    from boss_engine.services.skill_definitions import activate_authored_skill
    from boss_engine.vigil import settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    body = "---\nname: demo fleet\ndescription: demo\n---\n" + hs.knowledge_of(
        hs.normalise(hs.parse(hs.demo_skill_text())))
    sha = {"v": "a" * 40, "text": body}
    history = {"a" * 40: body}

    def fetcher(loc, ref):
        if ref in history:
            return ss.Fetched(sha=ref, text=history[ref], filename="SKILL.md")
        return ss.Fetched(sha=sha["v"], text=sha["text"], filename="SKILL.md")

    with pg.begin() as c:
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        started = hs.from_repo(c, get_settings(), oid, actor="person:test", kind="github",
                               locator="example-org/health/skills/demo", fetcher=fetcher)
    # A valid file is proposed as is (#549 re-test P-3): no agent rewrites it.
    assert started["status"] == "proposed" and started["job_id"] is None, started
    first = {**started["proposal"], "skill_source_id": started["skill_source_id"]}
    assert first["review"]["by"] == "BOSS"
    with pg.begin() as c:
        row = dict(c.execute(text("SELECT * FROM decisions WHERE id = :d"),
                             {"d": first["decision_id"]}).mappings().one())
        activate_authored_skill(c, row, "person:approver")
        c.execute(text("UPDATE skill_sources SET auto_update = true WHERE id = :i"),
                  {"i": first["skill_source_id"]})
        assert [s["version"] for s in hs.list_skills(c, pid)] == [1]
    sha.update(v="b" * 40, text=sha["text"].replace("availability: 0.995", "availability: 0.99"))
    parked = ss.sync_one(pg, get_settings(), first["skill_source_id"], fetcher=fetcher)
    assert parked["outcome"] == "parked", parked
    with pg.begin() as c:
        assert [s["version"] for s in hs.list_skills(c, pid)] == [1]   # not applied by itself
        pending = c.execute(text("SELECT pending_consent_id FROM skill_sources WHERE id = :i"),
                            {"i": first["skill_source_id"]}).scalar()
        open_ = c.execute(text("SELECT count(*) FROM decisions WHERE project_id = :p AND "
                               "status IN ('pending', 'open', 'waiting') AND id <> :d"),
                          {"p": pid, "d": first["decision_id"]}).scalar()
    # The valid upstream change waits as a diff a person approves, even with auto-update on.
    assert pending and pending != first["consent_id"], (pending, first)
    assert open_ >= 1


def test_vigil_agents_commit_their_own_runs_and_two_in_one_step_both_answer(pg, ops):
    """Acceptance D-01: an agent run is driven on its own connection and committed at every
    checkpoint — visible from another connection while the step's transaction is still open,
    and a second agent in the same step answers too."""
    from boss_engine.vigil import agents

    oid, pid = ops
    with pg.begin() as c:
        first = agents.run_agent(c, get_settings(), pid, role="validator", engine="scripted",
                                 model="", ask="VALIDATOR. Decide.", facts=_facts(),
                                 produces=["verdict", "reason"])
        with pg.connect() as other:
            seen = other.execute(text("SELECT status FROM agent_runs WHERE id = :r"),
                                 {"r": first.agent_run_id}).scalar()
        second = agents.run_agent(c, get_settings(), pid, role="validator", engine="scripted",
                                  model="", ask="VALIDATOR. Decide.", facts=_facts(),
                                  produces=["verdict", "reason"])
    assert seen is not None, "the agent run was not committed on its own"
    assert first.answered and second.answered
    assert first.fields["verdict"] == second.fields["verdict"] == "confirmed"


def test_a_health_skill_change_always_waits_for_a_person(pg, ops):
    """Acceptance D-02: whatever the autonomy policy, a health-skill decision is answered by a
    person — dev autonomy asks, and no setting approves it."""
    from boss_engine.services import autonomy_gate, decisions
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    with pg.begin() as c:
        # The validator engine is the default (a real one): the agent is refused in tests, so
        # the import is proposed validated by BOSS only — still a diff a person approves.
        got = hs.import_text(c, get_settings(), oid, actor="person:test",
                             text=hs.demo_skill_text())["proposal"]
        row = dict(c.execute(text("SELECT * FROM decisions WHERE id = :d"),
                             {"d": got["decision_id"]}).mappings().one())
        route = autonomy_gate.route(c, row)
        approved = decisions.approve_by_policy(c, got["decision_id"], project_id=pid,
                                               actor="autonomy", note="policy")
        status = c.execute(text("SELECT status FROM decisions WHERE id = :d"),
                           {"d": got["decision_id"]}).scalar()
    assert route.answer == "ask" and "health skill" in route.why, route
    assert approved is False and status == "pending"


def test_two_concurrent_admits_of_one_key_start_one_run(pg, ops):
    """#549 review: the find-then-start is under an advisory lock on (project, key), so two
    admits racing for the same key (two workers, a retried step beside its first try) never
    start two paid runs — the second waits for the first's commit and finds its run."""
    import threading

    from boss_engine.vigil import jobs

    oid, pid = ops
    key = f"vr_race{uuid.uuid4().hex[:8]}:val:f1"
    barrier = threading.Barrier(4)
    got: list[str] = []
    errors: list[BaseException] = []

    def admit():
        try:
            barrier.wait(timeout=30)
            with pg.connect() as c:
                got.append(jobs.admit(c, get_settings(), pid, key=key, role="validator",
                                      engine="scripted", model="", ask="VALIDATOR. Decide.",
                                      facts=_facts(), produces=["verdict", "reason"]))
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=admit) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors
    assert len(got) == 4 and len(set(got)) == 1, got
    with pg.begin() as c:
        n = c.execute(text("SELECT count(*) FROM agent_runs WHERE project_id = :p AND "
                           "finalize_ctx->'agent_step'->>'vigil_key' = :k"),
                      {"p": pid, "k": key}).scalar()
    assert n == 1


def test_a_lost_after_commit_hook_is_finished_by_the_poll(pg, ops, monkeypatch):
    """#549 review: the worker dies between the agent's settlement and its after-commit hook.
    The job poll sees the run ended with no done event and finishes it (idempotently, locked
    against a late hook): the job is proposed, once, never "running" forever."""
    from boss_engine.services import agent_run_worker
    from boss_engine.vigil import jobs
    from boss_engine.vigil import settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    with pg.begin() as c:
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        job = hs.draft_with_boss(c, get_settings(), oid, actor="person:test",
                                 brief="Draft the edge's health model.", name="edge lost",
                                 services=["nginx-edge"])
    monkeypatch.setattr(agent_run_worker, "_after_commit", lambda *_a, **_k: None)
    _work(pg)
    with pg.begin() as c:
        assert c.execute(text("SELECT status FROM agent_runs WHERE id = :i"),
                         {"i": job["job_id"]}).scalar() in jobs.ENDED
        assert hs.done_event(c, pid, job["job_id"]) is None        # the hook never ran
        first = hs.job_status(c, pid, job["job_id"])
    assert first["status"] == "proposed", first
    # A late hook (the worker came back) and a second poll change nothing.
    jobs.on_agent_run_settled(pg, job["job_id"])
    with pg.begin() as c:
        again = hs.job_status(c, pid, job["job_id"])
        n = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND event_type = "
                           "'vigil.skill_job.finished' AND entity_id = :i"),
                      {"p": pid, "i": job["job_id"]}).scalar()
    assert again["status"] == "proposed" and n == 1


# ── #549 laptop re-test ─────────────────────────────────────────────────────────────────────────

def _vigil_run(c, oid, pid, *, trigger, obo=None, grant=None, schedule_id=None, dedupe=None):
    """A Vigil task and one of its runs (index rows only), as tasks.start / the scope step
    leave them; returns the Vigil run id."""
    tid = f"vt_{uuid.uuid4().hex[:12]}"
    vrid = f"vr_{uuid.uuid4().hex[:20]}"
    wfr = f"wfr_{uuid.uuid4().hex[:12]}"
    c.execute(text("INSERT INTO vigil_tasks (org_id, id, project_id, name, created_by, "
                   "schedule_id) VALUES (:o, :i, :p, 'edge', 'test', :s)"),
              {"o": oid, "i": tid, "p": pid, "s": schedule_id})
    c.execute(text("INSERT INTO vigil_task_runs (workflow_run_id, org_id, task_id, task_version, "
                   "vigil_run_id, trigger, dry_run, actor, on_behalf_of, grant_id) VALUES "
                   "(:w, :o, :t, 1, :v, :tr, false, 'test', :obo, :g)"),
              {"w": wfr, "o": oid, "t": tid, "v": vrid, "tr": trigger, "obo": obo, "g": grant})
    return vrid


def _drop_jobs(pg, *run_ids):
    """These tests only look at how a job was stamped; their runs (fake principals) are never
    executed, so a later test's worker loop does not pick them up."""
    with pg.begin() as c:
        c.execute(text("UPDATE jobs SET status = 'cancelled' WHERE kind = 'agent.run' AND "
                       "payload->>'run_id' = ANY(:r)"), {"r": [r for r in run_ids if r]})
        # ...and their runs ended, so they hold no engine slot (jobs.take_engine_slot).
        c.execute(text("UPDATE agent_runs SET status = 'cancelled' WHERE id = ANY(:r)"),
                  {"r": [r for r in run_ids if r]})


def _job_identity(pg, run_id):
    with pg.begin() as c:
        return c.execute(text("SELECT on_behalf_of, grant_id, on_behalf_system FROM jobs WHERE "
                              "kind = 'agent.run' AND payload->>'run_id' = :r"),
                         {"r": run_id}).mappings().one()


@pytest.fixture()
def enforce(monkeypatch):
    monkeypatch.setattr(get_settings(), "authz_mode", "enforce")


def _person(c, oid, status="active"):
    pid_ = f"usr_{uuid.uuid4().hex[:12]}"
    c.execute(text("INSERT INTO identity_principals (id, org_id, kind, status, display_name) "
                   "VALUES (:i, :o, 'user', :s, 'Vigil tester')"), {"i": pid_, "o": oid, "s": status})
    return pid_


def test_a_run_now_runs_its_agents_for_the_person_who_pressed_it(pg, ops, enforce):
    """#549 re-test P-1: the root cause of a Run now is admitted on the worker, where nobody is
    acting; it acts for the person who pressed Run now (recorded at start), never for nobody.
    A final-answer turn acts for whoever its first run acted for."""
    from boss_engine.vigil import jobs

    oid, pid = ops
    with pg.begin() as c:
        pressed = _person(c, oid)
        vrid = _vigil_run(c, oid, pid, trigger="run_now", obo=pressed)
    with pg.connect() as c:
        rid = jobs.admit(c, get_settings(), pid, key=f"{vrid}:rc:p1", role="root_cause",
                         engine="scripted", model="", ask="ROOT CAUSE. Find it.",
                         facts={}, produces=["cause"])
        fid = jobs.admit(c, get_settings(), pid, key=f"{vrid}:rc:p1:final", role="root_cause",
                         engine="scripted", model="", ask="ROOT CAUSE. Answer now.",
                         facts={}, produces=["cause"])
    for r in (rid, fid):
        got = _job_identity(pg, r)
        assert got["on_behalf_of"] == pressed and not got["on_behalf_system"], got
    _drop_jobs(pg, rid, fid)
    # Re-checked at every admission: a person no longer active is no longer acted for.
    from boss_engine.vigil import agents

    with pg.begin() as c:
        c.execute(text("UPDATE identity_principals SET status = 'disabled' WHERE id = :i"),
                  {"i": pressed})
    with pg.connect() as c, pytest.raises(agents.AgentError, match="no longer an active member"):
        jobs.admit(c, get_settings(), pid, key=f"{vrid}:rc:p2", role="root_cause",
                   engine="scripted", model="", ask="ROOT CAUSE. Find it.", facts={},
                   produces=["cause"])


def test_a_run_with_nobody_behind_it_is_refused_saying_so(pg, ops, enforce):
    from boss_engine.vigil import agents, jobs

    oid, pid = ops
    with pg.begin() as c:
        vrid = _vigil_run(c, oid, pid, trigger="run_now")
    with pg.connect() as c, pytest.raises(agents.AgentError, match="acts for nobody"):
        jobs.admit(c, get_settings(), pid, key=f"{vrid}:val:f1", role="validator",
                   engine="scripted", model="", ask="VALIDATOR. Decide.", facts=_facts(),
                   produces=["verdict", "reason"])


def test_a_scheduled_run_acts_under_its_schedules_standing_grant(pg, ops, enforce, monkeypatch):
    """#549 re-test P-1: a scheduled run's agents act under the schedule's standing grant,
    re-checked at the admission (consent.schedule_acting); an ended grant is said."""
    from boss_engine.identity import consent
    from boss_engine.identity.lineage import Acting
    from boss_engine.services import workflow_schedules as ws
    from boss_engine.vigil import agents, jobs, tasks

    oid, pid = ops
    with pg.begin() as c:
        tasks.ensure_workflow(c, pid)
        sched = ws.create(c, project_id=pid, workflow_key=tasks.WORKFLOW_KEY, name="Vigil: edge",
                          cadence="daily", minute=0, actor="test",
                          input_data={"task_id": "vt_x", "fired_at": "{{fired_at}}"},
                          enabled=False)
        c.execute(text("UPDATE workflow_schedules SET on_behalf_of = 'usr_owner', grant_id = "
                       "'dgr_standing' WHERE id = :i"), {"i": sched["id"]})
        vrid = _vigil_run(c, oid, pid, trigger="schedule", schedule_id=sched["id"])
    seen = []

    def schedule_acting(db, row):
        seen.append((row["on_behalf_of"], row["grant_id"]))
        if row["grant_id"] == "dgr_ended":
            raise consent.AuthorityLost("grant_revoked")
        return Acting(principal_id=row["on_behalf_of"], org_id=oid, grant_id=row["grant_id"])

    monkeypatch.setattr(consent, "schedule_acting", schedule_acting)
    with pg.connect() as c:
        rid = jobs.admit(c, get_settings(), pid, key=f"{vrid}:val:f1", role="validator",
                         engine="scripted", model="", ask="VALIDATOR. Decide.", facts=_facts(),
                         produces=["verdict", "reason"])
    got = _job_identity(pg, rid)
    _drop_jobs(pg, rid)
    assert (got["on_behalf_of"], got["grant_id"]) == ("usr_owner", "dgr_standing"), got
    assert seen == [("usr_owner", "dgr_standing")]
    with pg.begin() as c:
        c.execute(text("UPDATE workflow_schedules SET grant_id = 'dgr_ended' WHERE id = :i"),
                  {"i": sched["id"]})
    with pg.connect() as c, pytest.raises(agents.AgentError, match="renew its authority"):
        jobs.admit(c, get_settings(), pid, key=f"{vrid}:val:f2", role="validator",
                   engine="scripted", model="", ask="VALIDATOR. Decide.", facts=_facts(),
                   produces=["verdict", "reason"])


def test_a_malformed_draft_gets_one_correction_then_is_proposed(pg, ops, monkeypatch):
    """#549 re-test P-2: the draft wrote ``slis`` as a list. BOSS refuses it with the reason
    (never an exception) and gives the author ONE correction turn with the problems and the
    schema; the corrected draft is proposed."""
    from boss_engine.vigil import scripted, settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    bad = ("kind: health_model\nschema: vigil.health_model/v1\nname: edge fixed\nslis:\n"
           "  - component: availability\n    signal: ok_ratio\ntargets: {availability: 0.99}\n")
    good = bad.replace("slis:\n  - component: availability\n    signal: ok_ratio\n",
                       "slis:\n  availability: {signal: ok_ratio}\n")
    asks = []

    def reply(prompt):
        asks.append("ONE CORRECTION" in prompt)
        import json as _j

        y = good if "ONE CORRECTION" in prompt else bad
        return "Scripted.\n" + _j.dumps({"outcome": "completed", "skill_yaml": y, "notes": "n"})

    monkeypatch.setattr(scripted, "reply", reply)
    with pg.begin() as c:
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        job = hs.draft_with_boss(c, get_settings(), oid, actor="person:test",
                                 brief="Draft the edge's health model.", name="edge fixed",
                                 services=["nginx-edge"])
    done = _job(pg, pid, job)
    assert asks == [False, True], asks
    assert done["status"] == "proposed", done


def test_a_draft_that_stays_malformed_fails_with_the_reason(pg, ops, monkeypatch):
    from boss_engine.vigil import scripted, settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    import json as _j

    monkeypatch.setattr(scripted, "reply", lambda prompt: "Scripted.\n" + _j.dumps({
        "outcome": "completed", "notes": "n",
        "skill_yaml": "kind: health_model\nname: edge bad\nslis: [1, 2]\n"}))
    with pg.begin() as c:
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        job = hs.draft_with_boss(c, get_settings(), oid, actor="person:test",
                                 brief="Draft it.", name="edge bad", services=["nginx-edge"])
    done = _job(pg, pid, job)
    assert done["status"] == "failed" and "slis: an object" in done["error"], done
    with pg.begin() as c:
        listed = hs.recent_jobs(c, pid)
    assert listed[0]["job_id"] == job["job_id"] and listed[0]["status"] == "failed"


def test_a_finish_that_keeps_raising_fails_the_job_after_its_tries(pg, ops, monkeypatch):
    """#549 re-test P-2: a finish that raises (not a refusal: a bug, the store) was retried on
    every poll for ever. It is counted, and after MAX_FINISH_TRIES the job is failed with it."""
    from boss_engine.services import agent_run_worker
    from boss_engine.vigil import settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    with pg.begin() as c:
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        job = hs.draft_with_boss(c, get_settings(), oid, actor="person:test",
                                 brief="Draft it.", name="edge boom", services=["nginx-edge"])

    def boom(*a, **k):
        raise RuntimeError("the store is down")

    monkeypatch.setattr(hs, "review_of", boom)
    monkeypatch.setattr(agent_run_worker, "_after_commit", lambda *_a, **_k: None)
    _work(pg)
    seen = []
    for _ in range(hs.MAX_FINISH_TRIES + 1):
        with pg.begin() as c:
            seen.append(hs.job_status(c, pid, job["job_id"])["status"])
    assert seen[:hs.MAX_FINISH_TRIES - 1] == ["running"] * (hs.MAX_FINISH_TRIES - 1), seen
    assert seen[-1] == "failed", seen
    with pg.begin() as c:
        got = hs.job_status(c, pid, job["job_id"])
    assert "the store is down" in got["error"]


def test_a_valid_file_is_proposed_as_is_without_an_agent(pg, ops, monkeypatch):
    """#549 re-test P-3: a valid file never reaches the normaliser (it once added fields and
    broke it); it is proposed as is."""
    from boss_engine.vigil import jobs, settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    admitted = []
    monkeypatch.setattr(jobs, "admit", lambda *a, **k: admitted.append(k) or "arun_x")
    with pg.begin() as c:
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        got = hs.import_text(c, get_settings(), oid, actor="person:test",
                             text=hs.demo_skill_text())
    assert admitted == [] and got["status"] == "proposed" and got["job_id"] is None
    assert got["proposal"]["review"]["by"] == "BOSS"


def test_an_invalid_file_the_agent_cannot_fix_fails_with_the_files_own_problems(pg, ops,
                                                                                 monkeypatch):
    from boss_engine.vigil import scripted, settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    import json as _j

    text_ = hs.demo_skill_text().replace("availability_cap: 69", "availability_cap: 69\n"
                                         "exclude_signals: 3", 1)
    mine = hs.validate(hs.normalise(hs.parse(text_)))
    assert any(p.startswith("exclude_signals:") for p in mine), mine
    monkeypatch.setattr(scripted, "reply", lambda prompt: "Scripted.\n" + _j.dumps({
        "outcome": "completed", "notes": "n", "skill_yaml": "kind: health_model\nslis: []\n"}))
    with pg.begin() as c:
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        job = hs.import_text(c, get_settings(), oid, actor="person:test", text=text_)
    done = _job(pg, pid, job)
    assert done["status"] == "failed" and done["error"].startswith(
        "the health skill is not valid: exclude_signals"), done


def test_a_failed_runs_card_is_closed_only_when_the_same_work_completed_later(pg, ops):
    """#549 re-test / review: a stale "Done — retry" card would re-run work a newer run already
    did. Superseded means EXACTLY the same work completed later: the same workflow version, the
    same input (a scheduled firing's time included) and, for a Vigil run, the same period. A
    newer run for another week, or on another version, never supersedes it."""
    from boss_engine.services import failure_owner as fo
    from boss_engine.vigil import tasks

    oid, pid = ops
    with pg.begin() as c:
        tasks.ensure_workflow(c, pid)
        defn, version = c.execute(text(
            "SELECT id, active_version_id FROM workflow_definitions WHERE project_id = :p "
            "AND workflow_key = :k"), {"p": pid, "k": tasks.WORKFLOW_KEY}).one()
        other_version = c.execute(text(
            "INSERT INTO workflow_versions (id, workflow_definition_id, project_id, version, "
            "spec, status, content_hash, created_by) SELECT :i, workflow_definition_id, "
            "project_id, version + 100, spec, status, content_hash || '-other', created_by "
            "FROM workflow_versions WHERE id = :v RETURNING id"),
            {"i": f"wfv_{uuid.uuid4().hex[:12]}", "v": version}).scalar()
        tid = f"vt_{uuid.uuid4().hex[:10]}"
        c.execute(text("INSERT INTO vigil_tasks (org_id, id, project_id, name, created_by) "
                       "VALUES (:o, :i, :p, 'edge', 'test')"), {"o": oid, "i": tid, "p": pid})
        n = iter(range(100))

        def run(status, inp, *, ver=version, week=None):
            rid = f"wfr_{uuid.uuid4().hex[:12]}"
            c.execute(text(
                "INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                "workflow_version_id, status, input, actor, created_at) VALUES (:i, :p, :d, :v, "
                ":s, CAST(:in AS jsonb), 'test', now() + make_interval(secs => :n))"),
                {"i": rid, "p": pid, "d": defn, "v": ver, "s": status, "n": next(n),
                 "in": __import__("json").dumps(inp)})
            if week is not None:
                c.execute(text(
                    "INSERT INTO vigil_task_runs (workflow_run_id, org_id, task_id, task_version, "
                    "trigger, period_start, period_end, dry_run, actor) VALUES (:w, :o, :t, 1, "
                    "'run_now', make_timestamptz(2026, 12, 1, 0, 0, 0) + make_interval(weeks => "
                    ":k), make_timestamptz(2026, 12, 8, 0, 0, 0) + make_interval(weeks => :k), "
                    "false, 'test')"), {"w": rid, "o": oid, "t": tid, "k": week})
            return rid

        sched = {"task_id": tid, "fired_at": "2026-12-07T00:00:00Z"}
        failed_w49 = run("failed", sched)
        run("completed", {**sched, "fired_at": "2026-12-14T00:00:00Z"})      # week 50
        assert fo.superseded_by(c, failed_w49) is None                         # another week
        assert fo.WorkflowRuns().still_failed(c, {"id": failed_w49}) is True

        now_49 = run("failed", {"task_id": tid}, week=0)
        run("completed", {"task_id": tid}, week=1)                            # another period
        run("completed", {"task_id": tid}, ver=other_version, week=0)        # another version
        assert fo.superseded_by(c, now_49) is None
        same = run("completed", {"task_id": tid}, week=0)                     # the same work
        assert fo.superseded_by(c, now_49) == same
        assert fo.WorkflowRuns().still_failed(c, {"id": now_49}) is False

        never_scoped = run("failed", {"task_id": tid})                         # no period known
        run("completed", {"task_id": tid}, week=0)
        assert fo.superseded_by(c, never_scoped) is None


def test_a_schedule_links_the_narrowest_covering_grant_and_audits_it(pg, ops, monkeypatch):
    """#549 review: saving a Vigil task's schedule links the saver's NARROWEST standing grant
    that covers Vigil's agents (never the broadest or longest-lived), and the link is written to
    the org's security log: who, which grant, which schedule."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace as NS

    from boss_engine.identity import consent, grants
    from boss_engine.services import workflow_schedules as ws
    from boss_engine.vigil import tasks

    oid, pid = ops
    with pg.begin() as c:
        person = _person(c, oid)
        tasks.ensure_workflow(c, pid)
        sched = ws.create(c, project_id=pid, workflow_key=tasks.WORKFLOW_KEY, name="Vigil: edge",
                          cadence="daily", minute=0, actor="test",
                          input_data={"task_id": "vt_x", "fired_at": "{{fired_at}}"},
                          enabled=False)
    later = datetime.now(timezone.utc) + timedelta(days=400)

    def grant(gid, agents, perms, projects, expires):
        return NS(id=gid, agent_ids=tuple(agents), permissions=frozenset(perms),
                  project_ids=tuple(projects), resources={}, expires_at=expires,
                  task_run_id=None, authority_kind=None)

    broad = grant("dlg_broad", ["agt_v", "agt_r", "agt_x", "agt_y"], ["a", "b", "c"], [], later)
    narrow = grant("dlg_narrow", ["agt_v", "agt_r"], ["a"], [pid],
                   datetime.now(timezone.utc) + timedelta(days=30))
    monkeypatch.setattr(grants, "for_person", lambda pid_, db=None: [broad, narrow])
    monkeypatch.setattr(grants, "covers", lambda g, **k: True)
    monkeypatch.setattr(grants, "is_boss_kept_authority", lambda g: False)
    monkeypatch.setattr(consent, "_agents", lambda c, p, keys: [NS(agent_id="agt_v"),
                                                                NS(agent_id="agt_r")])
    ctx = NS(principal=NS(id=person, org_id=oid, kind=NS(value="user")), run_token=None,
             on_behalf_of=None, chain=NS(to_boss_chain=lambda: []), credential=None,
             session=None, ip=None, user_agent=None, request_id=None, is_human_session=True)
    with pg.begin() as c:
        tasks._link_standing(c, pid, sched["id"], ctx)
    with pg.begin() as c:
        row = c.execute(text("SELECT on_behalf_of, grant_id FROM workflow_schedules WHERE id = :i"),
                        {"i": sched["id"]}).mappings().one()
        ev = c.execute(text(
            "SELECT actor_principal_id, target_id, details FROM identity_security_events WHERE "
            "org_id = :o AND event_type = 'vigil.schedule.grant_linked'"), {"o": oid}
        ).mappings().all()
    assert (row["on_behalf_of"], row["grant_id"]) == (person, "dlg_narrow"), row
    assert len(ev) == 1 and ev[0]["actor_principal_id"] == person
    assert ev[0]["target_id"] == sched["id"] and ev[0]["details"]["grant_id"] == "dlg_narrow"


# ── #549 re-test round 3 ─────────────────────────────────────────────────────────────────────

def _recorded_run(c, pid, key, *, status="failed", error="", messages=None):
    """An agent run as the laptop recorded it (status, error, messages), under a Vigil key."""
    import json as _j

    rid = f"arun_{uuid.uuid4().hex[:16]}"
    c.execute(text(
        "INSERT INTO agent_runs (id, project_id, status, messages, transcript, usage, "
        "output_text, finalize_ctx, error) VALUES (:i, :p, :s, CAST(:m AS jsonb), '[]'::jsonb, "
        "'{}'::jsonb, '', CAST(:f AS jsonb), :e)"),
        {"i": rid, "p": pid, "s": status, "e": error or None,
         "m": _j.dumps(messages or []),
         "f": _j.dumps({"agent_step": {"vigil_key": key, "vigil_role": "root_cause"}})})
    return rid


RATE_LIMITED = ('RuntimeError: codex CLI exited 1: {"type":"error","message":"exceeded retry '
                'limit, last status: 429 Too Many Requests"}')
FOUND = [{"role": "assistant", "content": "Reading the series.", "tool_calls": [
             {"id": "c1", "function": {"name": "vigil_series", "arguments": "{}"}}]},
         {"role": "tool", "tool_call_id": "c1", "content": '{"id": "skinv_1", "result": '
          '{"summary": "5xx rose from 0.2% to 4.1% at 08:35"}}'}]


def test_a_rate_limited_root_cause_runs_again_then_its_final_turn_is_told_its_findings(pg, ops):
    """#549 re-test 1a, from the recorded run shape: an agent run that ended failed on "429 Too
    Many Requests" is run again (``:r1``), the caller keeps the first run's id; a run that then
    fails for another reason gets its final-answer turn, told what it found."""
    import json as _j

    from boss_engine.vigil import jobs

    oid, pid = ops
    key = f"vr_{uuid.uuid4().hex[:20]}:rc:p1"
    with pg.begin() as c:
        base = _recorded_run(c, pid, key, error=RATE_LIMITED, messages=FOUND)
    kw = dict(key=key, role="root_cause", engine="scripted", model="", ask="ROOT CAUSE. Find.",
              facts={}, produces=["cause", "first_failure", "impact"])
    # It just ended: the retry WAITS its backoff (60 s, or the provider's Retry-After).
    with pg.connect() as c:
        st = jobs.step(c, get_settings(), pid, **kw)
    assert st["status"] == "pending" and st.get("backoff") == jobs.BACKOFF_S, st
    with pg.begin() as c:
        assert jobs.find(c, pid, f"{key}:r1") is None
        c.execute(text("UPDATE agent_runs SET updated_at = now() - interval '2 minutes' "
                       "WHERE id = :i"), {"i": base})
    with pg.connect() as c:
        st = jobs.step(c, get_settings(), pid, **kw)
    assert st["status"] == "pending" and st["run_id"] == base, st
    with pg.begin() as c:
        retry = jobs.find(c, pid, f"{key}:r1")
        assert retry is not None
        c.execute(text("UPDATE agent_runs SET status = 'failed', error = 'RuntimeError: the '"
                       "'tool layer broke', messages = CAST(:m AS jsonb) WHERE id = :i"),
                  {"i": retry["id"], "m": _j.dumps(FOUND)})
        c.execute(text("UPDATE jobs SET status = 'cancelled' WHERE kind = 'agent.run' AND "
                       "payload->>'run_id' = :r"), {"r": retry["id"]})
    with pg.connect() as c:
        st = jobs.step(c, get_settings(), pid, **kw)
    assert st["status"] == "pending" and st["run_id"] == base
    with pg.begin() as c:
        final = c.execute(text(
            "SELECT id, messages FROM agent_runs WHERE project_id = :p AND "
            "finalize_ctx->'agent_step'->>'vigil_key' = :k"),
            {"p": pid, "k": f"{key}:r1:final"}).mappings().one()
        assert jobs.find(c, pid, f"{key}:r2") is None              # not transient: no retry
    told = _j.dumps(final["messages"])
    assert "4.1%" in told and "REFERENCE DATA" in told, told[:2000]
    _drop_jobs(pg, final["id"])


def test_a_draft_whose_signals_return_no_data_is_corrected_then_warned(pg, ops, monkeypatch):
    """#549 re-test 2: the live check's no-data SLIs feed the correction turn; a skill still
    returning no data is proposed only with a warning."""
    from boss_engine.vigil import scripted, settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    asks = []
    monkeypatch.setattr(scripted, "reply", lambda prompt: (asks.append(
        "ONE CORRECTION" in prompt), "Scripted.\n" + __import__("json").dumps({
            "outcome": "completed", "notes": "n", "skill_yaml":
            "kind: health_model\nname: edge live\nslis:\n  availability: {signal: invented}\n"
            "targets: {availability: 0.99}\n"}))[1])
    monkeypatch.setattr(hs, "live_for", lambda *a, **k: {"ok": False, "checks": [
        {"sli": "availability", "signal": "invented", "returns_data": False,
         "plausible": False, "note": "no data"}]})
    with pg.begin() as c:
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        job = hs.draft_with_boss(c, get_settings(), oid, actor="person:test",
                                 brief="Draft it.", name="edge live", services=["nginx-edge"])
    done = _job(pg, pid, job)
    assert asks == [False, True], asks                     # the no-data finding was corrected
    assert done["status"] == "proposed", done
    assert done["proposal"]["warnings"] and "no SLI" in done["proposal"]["warnings"][0]


def test_a_stuck_draft_is_failed_by_the_sweep(pg, ops):
    """#549 re-test 3: a draft whose agent run never finished (a broken build's) is failed with
    the reason once it is stale, instead of "Working" for ever."""
    import json as _j
    from datetime import datetime, timedelta, timezone

    from boss_engine.vigil import skills as hs

    oid, pid = ops
    rid = f"arun_{uuid.uuid4().hex[:16]}"
    with pg.begin() as c:
        c.execute(text(
            "INSERT INTO agent_runs (id, project_id, status, messages, transcript, usage, "
            "output_text, finalize_ctx, created_at) VALUES (:i, :p, 'running', '[]'::jsonb, "
            "'[]'::jsonb, '{}'::jsonb, '', CAST(:f AS jsonb), :t)"),
            {"i": rid, "p": pid, "t": datetime.now(timezone.utc) - timedelta(hours=9),
             "f": _j.dumps({"agent_step": {"vigil_key": f"skill:{oid}:health_edge:1",
                                           "vigil_job": {"kind": "skill", "org_id": oid,
                                                         "draft": True}}})})
    assert hs.sweep_stale_jobs(pg, pid) == 1
    with pg.begin() as c:
        got = hs.job_status(c, pid, rid)
        listed = {j["job_id"]: j for j in hs.recent_jobs(c, pid)}
    assert got["status"] == "failed" and "stopped without an outcome" in got["error"]
    assert listed[rid]["status"] == "failed"
    assert hs.sweep_stale_jobs(pg, pid) == 0                     # once


def test_an_engine_runs_at_most_its_slots_of_vigil_agents_at_once(pg, ops):
    """#550 review: an install-wide slot per engine across every Vigil agent (validator, root
    cause, skill author), counted under an advisory lock; a full engine starts nothing — a
    workflow step waits, a person is told."""
    from boss_engine.vigil import jobs, settings_store

    oid, pid = ops
    with pg.begin() as c:
        settings_store.put_org(c, oid, {"parallelism": {"agent_slots": {"scripted": 1}}},
                               actor="test", check_engines=False)
        # Other tests' runs on this database hold no scripted slot from here on.
        c.execute(text("UPDATE agent_runs SET status = 'cancelled' WHERE status NOT IN "
                       "('completed', 'failed', 'cancelled', 'rolled_back', 'denied', 'stopped', "
                       "'drained') AND lower(finalize_ctx->'agent_step'->'engine_pin'->>'engine') "
                       "= 'scripted'"))
    kw = dict(role="validator", engine="scripted", model="", ask="VALIDATOR. Decide.",
              facts=_facts(), produces=["verdict", "reason"])
    vr = f"vr_{uuid.uuid4().hex[:20]}"
    with pg.connect() as c:
        first = jobs.admit(c, get_settings(), pid, key=f"{vr}:val:f1", **kw)
        with pytest.raises(jobs.EngineBusy, match="limit at once \\(1\\)"):
            jobs.admit(c, get_settings(), pid, key=f"{vr}:val:f2", **kw)
        st = jobs.step(c, get_settings(), pid, key=f"{vr}:val:f2", **kw)
    assert st["status"] == "pending" and st.get("queued") and st["run_id"] is None, st
    _drop_jobs(pg, first)                                   # the first ended: a slot is free
    with pg.connect() as c:
        st = jobs.step(c, get_settings(), pid, key=f"{vr}:val:f2", **kw)
    assert st["status"] == "pending" and st["run_id"] and not st.get("queued"), st
    _drop_jobs(pg, st["run_id"])


def _people(c, oid, n):
    return [_person(c, oid) for _ in range(n)]


@pytest.mark.parametrize("people", [1, 2])
def test_a_drafted_skill_is_never_approved_by_the_person_who_asked_for_it(pg, ops, people):
    """#550 review: the person who pressed Draft / Import / From a repo is the proposal's
    requester. In a multi-person org they may not approve it (someone else does); in a
    single-person install they may, recorded as the separation-of-duties exception — and the
    card says which, honestly."""
    from boss_engine.services import separation_of_duties as sod
    from boss_engine.vigil import settings_store
    from boss_engine.vigil import skills as hs

    oid, pid = ops
    with pg.begin() as c:
        who = _people(c, oid, people)
        settings_store.put_org(c, oid, {"validator": {"engine": "scripted", "model": ""}},
                               actor="test", check_engines=False)
        got = hs.import_text(c, get_settings(), oid, actor=who[0], text=hs.demo_skill_text())
        dec = dict(c.execute(text("SELECT * FROM decisions WHERE id = :d"),
                             {"d": got["proposal"]["decision_id"]}).mappings().one())
        assert sod.requesters(c, dec) == [who[0]]
        said = sod.refusal(c, dec, [who[0]], actor=who[0])
        waived = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p AND "
                                "event_type = :e AND entity_id = :d"),
                           {"p": pid, "e": sod.WAIVED_EVENT, "d": dec["id"]}).scalar()
        if people > 1:
            assert said and "someone else approves it" in said
            assert sod.refusal(c, dec, [who[1]], actor=who[1]) is None
            assert "someone else approves it" in str(dec["recommendation"])
            assert waived == 0
        else:
            assert said is None and waived == 1             # allowed, and recorded
            assert "the only person here" in str(dec["recommendation"])


# ── final acceptance (main 65ada8f25) ───────────────────────────────────────────────────────────

def test_a_card_links_the_run_that_produced_it_and_counts_every_attempt(pg, ops):
    """M2 + M3: a root cause whose first run a provider refused (429) and whose retry found the
    cause: the answer links the RETRY (the run that produced the card), its cost holds both
    runs' spend (as the run's totals do), and a poll that knows only the first run finds it."""
    import json as _j

    from boss_engine.vigil import jobs
    from boss_engine.vigil.rootcause import _has_run, card_from

    oid, pid = ops
    key = f"vr_{uuid.uuid4().hex[:20]}:rc:p1"
    ok = ('Scripted.\n{"outcome": "completed", "cause": "release r2026.12", '
          '"first_failure": "na-east-1 08:35", "impact": "4 regions", "confidence": 0.8}')
    with pg.begin() as c:
        base = _recorded_run(c, pid, key, error=RATE_LIMITED)
        retry = _recorded_run(c, pid, f"{key}:r1", status="completed")
        for rid, toks, micros, out in ((base, 40_000, 120_000, ""), (retry, 60_000, 200_000, ok)):
            c.execute(text("UPDATE agent_runs SET usage = CAST(:u AS jsonb), output_text = :o, "
                           "updated_at = now() - interval '5 minutes' WHERE id = :i"),
                      {"i": rid, "o": out, "u": _j.dumps({"prompt_tokens": toks,
                                                          "completion_tokens": 0,
                                                          "cost_usd_micros": micros})})
    with pg.connect() as c:
        st = jobs.step(c, get_settings(), pid, key=key, role="root_cause", engine="scripted",
                       model="", ask="ROOT CAUSE.", facts={},
                       produces=["cause", "first_failure", "impact"])
        spent = jobs.spent_on(c, pid, key)
    assert st["status"] == "ended" and st["run_id"] == base, st
    ans = st["answer"]
    assert ans.agent_run_id == retry                       # M3: the run that produced it
    assert ans.tokens == 100_000 == spent["tokens"]        # M2: every attempt's spend
    assert abs(ans.cost_usd - spent["usd"]) < 1e-9
    card = card_from(ans, {"id": "p1", "title": "edge"}, {"problem": {"title": "edge"}})
    assert card["agent_run_id"] == retry and _has_run(card, base) and _has_run(card, retry)


def test_signing_a_run_never_waits_on_a_step_row_the_advancer_holds(pg, ops):
    """M4: the deadlock. The advancer holds a STEP row it claimed and then takes the run's row;
    the tick's signer held the run's row and waited on that step row (DeadlockDetected on every
    tick while a Vigil step waited on its agents). The signer now skips a held step row."""
    from boss_engine.services import agent_acts
    from boss_engine.vigil import tasks

    oid, pid = ops
    with pg.begin() as c:
        tasks.ensure_workflow(c, pid)
        defn, version = c.execute(text(
            "SELECT id, active_version_id FROM workflow_definitions WHERE project_id = :p "
            "AND workflow_key = :k"), {"p": pid, "k": tasks.WORKFLOW_KEY}).one()
        run = f"wfr_{uuid.uuid4().hex[:12]}"
        step = f"wfs_{uuid.uuid4().hex[:12]}"
        c.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                       "workflow_version_id, status, actor) VALUES (:i, :p, :d, :v, 'running', "
                       "'test')"), {"i": run, "p": pid, "d": defn, "v": version})
        c.execute(text("INSERT INTO workflow_step_runs (id, workflow_run_id, project_id, step_id, "
                       "step_kind, status) VALUES (:i, :r, :p, 'root_cause', 'capability', "
                       "'leased')"), {"i": step, "r": run, "p": pid})
    advancer, signer = pg.connect(), pg.connect()
    try:
        a = advancer.begin()
        advancer.execute(text("SELECT 1 FROM workflow_step_runs WHERE id = :i FOR UPDATE"),
                         {"i": step})
        s = signer.begin()
        signer.execute(text("SET LOCAL lock_timeout = '3s'"))
        signer.execute(text("SELECT 1 FROM workflow_runs WHERE id = :i FOR UPDATE"),
                       {"i": run})
        # Before the fix this waited on the advancer (and the advancer, next, on the run row).
        assert agent_acts._stamp_output(signer, step, "act_x") is False
        s.commit()
        advancer.execute(text("SELECT 1 FROM workflow_runs WHERE id = :i FOR UPDATE"),
                         {"i": run})                         # the advancer goes on
        a.commit()
        with pg.begin() as c:
            assert agent_acts._stamp_output(c, step, "act_x") is True   # stamped later
    finally:
        advancer.close()
        signer.close()


def test_a_closed_act_whose_stamp_was_skipped_is_stamped_by_reconcile(pg, ops):
    """#552 review: a step already over when its act was opened is signed and CLOSED in one pass;
    if the advancer held its row then, the stamp was skipped and sync_run (open acts only) never
    came back. reconcile re-stamps recently closed acts whose step has no act_id."""
    from boss_engine.services import agent_acts
    from boss_engine.vigil import tasks

    oid, pid = ops
    with pg.begin() as c:
        tasks.ensure_workflow(c, pid)
        defn, version = c.execute(text(
            "SELECT id, active_version_id FROM workflow_definitions WHERE project_id = :p "
            "AND workflow_key = :k"), {"p": pid, "k": tasks.WORKFLOW_KEY}).one()
        run = f"wfr_{uuid.uuid4().hex[:12]}"
        step = f"wfs_{uuid.uuid4().hex[:12]}"
        c.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                       "workflow_version_id, status, actor) VALUES (:i, :p, :d, :v, 'completed', "
                       "'test')"), {"i": run, "p": pid, "d": defn, "v": version})
        c.execute(text("INSERT INTO workflow_step_runs (id, workflow_run_id, project_id, step_id, "
                       "step_kind, status, output) VALUES (:i, :r, :p, 'root_cause', "
                       "'capability', 'succeeded', '{\"ran_as\": {}}'::jsonb)"),
                  {"i": step, "r": run, "p": pid})
        act = agent_acts.open_act(c, project_id=pid, kind="step", role_key="vigil_root_cause",
                                  how="named", handed_by_kind="boss", accountable="test",
                                  subject_kind="workflow_step_run", subject_id=step,
                                  label="Root cause · test", workflow_run_id=run,
                                  step_id="root_cause")
        agent_acts.close_act(c, act, status="complete")
    advancer = pg.connect()
    try:
        held = advancer.begin()
        advancer.execute(text("SELECT 1 FROM workflow_step_runs WHERE id = :i FOR UPDATE"),
                         {"i": step})
        with pg.begin() as c:                                # held: skipped, never waits
            c.execute(text("SET LOCAL lock_timeout = '3s'"))
            assert agent_acts.restamp_closed(c, pid) == 0
        held.commit()
    finally:
        advancer.close()
    with pg.begin() as c:
        agent_acts.reconcile(c, pid)
        out = c.execute(text("SELECT output FROM workflow_step_runs WHERE id = :i"),
                        {"i": step}).scalar()
    assert out["act_id"] == act and out["ran_as"]["act_id"] == act
    with pg.begin() as c:
        assert agent_acts.restamp_closed(c, pid) == 0        # once
