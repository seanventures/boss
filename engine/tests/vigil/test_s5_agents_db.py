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
    assert run["finalize_ctx"]["agent_step"]["engine_pin"] == {"engine": "scripted",
                                                               "model": "scripted-v1"}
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
    first = {**_job(pg, pid, started)["proposal"],
             "skill_source_id": started["skill_source_id"]}
    assert first["review"]["by"].startswith("agent:vigil_skill_author")
    with pg.begin() as c:
        row = dict(c.execute(text("SELECT * FROM decisions WHERE id = :d"),
                             {"d": first["decision_id"]}).mappings().one())
        activate_authored_skill(c, row, "person:approver")
        c.execute(text("UPDATE skill_sources SET auto_update = true WHERE id = :i"),
                  {"i": first["skill_source_id"]})
        assert [s["version"] for s in hs.list_skills(c, pid)] == [1]
    sha.update(v="b" * 40, text=sha["text"].replace("availability: 0.995", "availability: 0.99"))
    parked = ss.sync_one(pg, get_settings(), first["skill_source_id"], fetcher=fetcher)
    assert parked["outcome"] == "parked" and parked["job_id"], parked
    with pg.begin() as c:
        assert [s["version"] for s in hs.list_skills(c, pid)] == [1]   # the agent is working
    got = _job(pg, pid, {"status": "running", "job_id": parked["job_id"]})["proposal"]
    with pg.begin() as c:
        assert [s["version"] for s in hs.list_skills(c, pid)] == [1]   # not applied by itself
        note = c.execute(text("SELECT recommendation FROM decisions WHERE id = :d"),
                         {"d": got["decision_id"]}).scalar()
    assert "vigil_skill_author" in str(note)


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
