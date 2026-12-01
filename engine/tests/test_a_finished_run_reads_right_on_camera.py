"""A FINISHED RUN READS RIGHT ON CAMERA (the config-onboarding run that ended rejected, recorded for
the second demo video). Each is a class, fixed where the words are made:

  1. an ended run (rejected, failed, cancelled) asks nobody for anything: its build's still-open
     change is not the work's "Your move: Merge change #26" (work._run_items, ENDED_RUN);
  2. one cost per step: the run report reads the chain's per-step spend (agent_acts.step_spend,
     every attempt), the number the step panel shows — not only the build the step awaits;
  3. a run whose Acceptance step never ran reads "Not checked" in its report, never an older
     check's "Not accepted";
  5. with no channel, a notify step whose run already commented on its pull request says the
     author was told there, never "Nobody was told";
  6. a finding's title is what it says — no "FINDING: HIGH Makefile:40" prefix, no gate count;
  7. a stored halt reason ("authority revoked: expired") is said in words on every read.
"""
from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from boss_engine.identity.cascade import halt_words
from boss_engine.services import run_retrospective, workflow_capability_runner as runner
from boss_engine.services.acceptance import ledger

from .test_every_build_gets_a_more_tests_pass import _run
from .test_workflow_capability_runner import eng, project  # noqa: F401 - fixtures by name


def _build(c, project, run_id, *, pr=26, decision=None, status="completed"):  # noqa: F811
    rid = f"crun_{uuid.uuid4().hex[:20]}"
    c.execute(text(
        "INSERT INTO code_task_runs (id, project_id, status, phase, title, finalize_ctx, "
        "pull_request_url, pull_request_number, decision_id) VALUES (:i, :p, :s, 'done', "
        "'Lumen Pay tenant onboarding', CAST(:f AS JSONB), :u, :n, :d)"),
        {"i": rid, "p": project, "s": status, "n": pr, "d": decision,
         "u": f"http://boss-local/local_ng/gateway/pull/{pr}",
         "f": json.dumps({"workflow_run_id": run_id})})
    return rid


def _merge_decision(c, project):  # noqa: F811
    did = f"dec_{uuid.uuid4().hex[:16]}"
    c.execute(text("INSERT INTO decisions (id, project_id, question, recommendation) "
                   "VALUES (:i, :p, 'Merge change #26?', '{}'::jsonb)"), {"i": did, "p": project})
    return did


# ── 1. an ended run asks nothing ──────────────────────────────────────────────────────────────

def test_an_ended_run_never_asks_for_its_open_merge(eng, project):  # noqa: F811
    from boss_engine.services.project_experience import work

    with eng.begin() as c:
        run = _run(c, project)
        _build(c, project, run["id"], decision=_merge_decision(c, project))
        c.execute(text("UPDATE workflow_definitions SET namespace = 'product' WHERE id = "
                       "(SELECT workflow_definition_id FROM workflow_runs WHERE id = :r)"),
                  {"r": run["id"]})
        c.execute(text("UPDATE workflow_runs SET status = 'waiting' WHERE id = :r"), {"r": run["id"]})
        live = next(w for w in work.items(c, project) if w["id"] == run["id"])
        # While the run waits, the merge is the person's move.
        assert live["state"] == "needs_you" and live["links"]["merge_pr"]["number"] == 26
        for status in ("rejected", "failed", "cancelled"):
            c.execute(text("UPDATE workflow_runs SET status = :s WHERE id = :r"),
                      {"s": status, "r": run["id"]})
            ended = next(w for w in work.items(c, project) if w["id"] == run["id"])
            assert ended["state"] != "needs_you", status
            assert ended["links"]["merge_pr"] is None, status
            assert ended["action_label"] is None, status


# ── 2. one cost per step ──────────────────────────────────────────────────────────────────────

def test_the_report_reads_each_steps_cost_from_the_chain(eng, project, monkeypatch):  # noqa: F811
    from boss_engine.services import agent_acts

    with eng.begin() as c:
        run = _run(c, project)
        # Two attempts of the build step: the retry is the one the step awaits.
        first = _build(c, project, run["id"])
        retry = _build(c, project, run["id"])
        for crun, micros in ((first, 1_664_141), (retry, 1_826_436)):
            c.execute(text("INSERT INTO llm_calls (id, project_id, code_task_run_id, stage, role, "
                           "model, cost_usd_micros, included_in_subscription, ok) VALUES "
                           "(:i, :p, :r, 'implement', 'implement', 'm', :m, true, true)"),
                      {"i": f"llm_{uuid.uuid4().hex[:16]}", "p": project, "r": crun, "m": micros})
        c.execute(text("UPDATE workflow_step_runs SET status = 'succeeded', started_at = now(), "
                       "completed_at = now(), output = CAST(:o AS JSONB) WHERE workflow_run_id = :r "
                       "AND step_id = 'build'"),
                  {"r": run["id"], "o": json.dumps({"await": {"kind": "code_task", "id": retry}})})
    # The chain (what the step panel reads) sums both attempts.
    monkeypatch.setattr(agent_acts, "chain", lambda *a, **k: {"steps": {
        "build": {"cost_usd": 0.0, "included_usd": 3.490577, "attempts": 2}}})
    with eng.begin() as c:
        report = run_retrospective.assemble_workflow(c, project, run["id"])
    step = next(s for s in report["steps"] if s["step_id"] == "build")
    assert step["included_usd"] == 3.490577 and step["usd"] == 0.0
    assert report["included_usd"] == 3.490577 and report["total_usd"] == 0.0
    # No chain (an older run): the report keeps its own per-build sums.
    monkeypatch.setattr(agent_acts, "chain", lambda *a, **k: None)
    with eng.begin() as c:
        report = run_retrospective.assemble_workflow(c, project, run["id"])
    assert next(s for s in report["steps"] if s["step_id"] == "build")["included_usd"] == 1.826436


# ── 3. a skipped Acceptance step is Not checked ──────────────────────────────────────────────

def test_a_skipped_acceptance_step_is_not_checked():
    spec = {"steps": [{"id": "acceptance", "capability": "acceptance"}, {"id": "fix"}]}
    rows = [{"step_id": "fix", "status": "succeeded", "output": {}},
            {"step_id": "acceptance", "status": "skipped", "output": {"reason": "path_not_reached"}}]
    why = run_retrospective.acceptance_step_not_run(spec, rows)
    assert why == "the run ended before it"
    banner = run_retrospective.not_checked_banner(why)
    assert banner["verdict"] == "not_run" and banner["accepted"] is False
    assert "Not checked" in banner["headline"] and "Not accepted" not in banner["headline"]
    ran = [{"step_id": "acceptance", "status": "succeeded", "output": {}}]
    assert run_retrospective.acceptance_step_not_run(spec, ran) is None
    assert run_retrospective.acceptance_step_not_run({"steps": [{"id": "fix"}]}, rows[:1]) is None


# ── 5. the pull request was the channel ──────────────────────────────────────────────────────

def test_notify_with_no_channel_says_the_pull_request_comment_told_them(eng, project):  # noqa: F811
    with eng.begin() as c:
        run = _run(c, project)
        ctx = {"run_id": run["id"]}
        out = runner._notify(c, None, project, {"id": "not_passing"}, ctx, {})  # noqa: SLF001
        assert out["note"].startswith("Nobody was told")
        crun = _build(c, project, run["id"])
        c.execute(text("INSERT INTO events (id, project_id, event_type, actor, entity_type, "
                       "entity_id, data) VALUES (:i, :p, 'code_task.review_comments_posted', "
                       "'test', 'code_task_run', :e, '{\"posted\": true}'::jsonb)"),
                  {"i": f"evt_{uuid.uuid4().hex[:16]}", "p": project, "e": crun})
        out = runner._notify(c, None, project, {"id": "not_passing"}, ctx, {})  # noqa: SLF001
    assert out["told_via"] == "pull_request_comment"
    assert out["pull_request_url"].endswith("/pull/26")
    assert out["note"].startswith("Told on the pull request: BOSS's comment on change #26")
    assert "Nobody was told" not in out["note"]


# ── 6. clean finding titles ──────────────────────────────────────────────────────────────────

def test_a_finding_title_is_what_it_says():
    got = ledger.finding_line("FINDING: HIGH Makefile:40 — After promotion, production verifies "
                              "JWTs against staging's JWKS.")
    assert got["title"] == "After promotion, production verifies JWTs against staging's JWKS."
    assert (got["severity"], got["path"], got["line"]) == ("high", "Makefile", 40)
    assert ledger.title_of("Must-haves: 0 met, 0 partial, 30 missing") == "30 of 30 must-haves not met"
    assert ledger.title_of("**FINDING: MINOR pricing/rules.py:8** — the tiers are ordered [new]") \
        == "the tiers are ordered"
    assert ledger.title_of("Makefile run-staging runs docker compose — not the Go binary") == \
        "Makefile run-staging runs docker compose"
    # The fingerprint is unchanged by the clean title: a live row is still found again.
    line = "FINDING: HIGH Makefile:40 — After promotion"
    assert ledger.review_fingerprint(None, line) == ledger.review_fingerprint(None, line + " ")


def test_a_reviewer_line_lands_with_its_anchor_and_a_clean_title(eng, project):  # noqa: F811
    lineage = f"crun_{uuid.uuid4().hex[:12]}"
    with eng.begin() as c:
        ledger.observe_review(c, project_id=project, lineage=lineage, run_id=None, comments=[
            {"body": "FINDING: HIGH internal/auth/jwks.go:55 — JWKS retrieval accepts an HTTP URL",
             "severity": "blocker", "stage": "security_check"}])
        row = c.execute(text("SELECT title, path, line FROM findings WHERE project_id = :p AND "
                             "lineage_root_run_id = :l"), {"p": project, "l": lineage}).mappings().one()
    assert row["title"] == "JWKS retrieval accepts an HTTP URL"
    assert (row["path"], row["line"]) == ("internal/auth/jwks.go", 55)


# ── 7. a halt reason in words ────────────────────────────────────────────────────────────────

def test_a_halt_reason_is_said_in_words():
    assert halt_words("authority revoked: expired") == (
        "Stopped: the permission it ran under expired. Start it again to continue.")
    assert halt_words("authority revoked: person left the org") == (
        "Stopped: the permission it ran under was withdrawn (person left the org).")
    assert halt_words(None) is None and halt_words("a build failed") == "a build failed"
    from boss_engine.services.command_center import _first_line

    assert "authority revoked" not in _first_line("authority revoked: expired")
