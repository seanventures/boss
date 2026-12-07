"""WHEN NO STANDARD WORKFLOW FITS, AGENTS AGREE ONE AND DRAFT IT (BOSSAPP-1571, T8;
docs/design/DYNAMIC_WORKFLOW_DESIGN.md §1.2, §2, §3.1, §5, §6.2).

Pinned here, on a scripted model (no live model, deterministic):

* a FORK keeps every base step and gate and adds what was missing (spliced, then compiled and
  checked like any draft); a fork that cannot be made falls back to the best standard;
* a DESIGN MEETING seats agents through `agent_seat` — the PM, the chief architect, acceptance,
  the security reviewer and up to two template-linked specialists from T4's ranker — never the
  PRD panel's fallback; runs two rounds and a facilitator's JSON; produces a draft with who
  proposed each step and why, the dissent and the missing grants; stores it UNPUBLISHED (a
  `draft` definition hidden from the library, and a provenance row) and grants nothing;
* CAPS: cost, wall clock, rounds, 12 steps (one repair, then fall back) and at most 14 model
  calls; an error falls back too; the project keeps running its best standard either way;
* no model call is ever made inside a transaction or while an advisory lock is held;
* the 20-brief eval set gets its expected reuse / fork / design outcome end to end.
"""
from __future__ import annotations

import json
import os
import types
import uuid
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from boss_engine.services import meeting_service, workflow_design as wd
from boss_engine.services import workflow_fit, workflow_guardrails as guard

ROOT = Path(__file__).resolve().parents[2]
SPECPACK = ROOT / "packages" / "specpack"
EVAL = json.loads((Path(__file__).parent / "fixtures" / "workflow_fit_eval.json").read_text())
CAST = ("pm", "chief_architect", "acceptance_agent", "qa", "security_reviewer",
        "engineering_captain", "backend_engineer", "frontend_engineer", "software_engineer",
        "sre", "docs_writer", "adversarial_reviewer", "release_manager", "deployment_manager",
        "media_publisher", "pipeline_orchestrator")
STANDARDS = frozenset({"minor_feature", "standard_product_delivery", "backend_service_setup",
                       "data_migration", "fast_fix", "easy_mode_mvp"})


def _shipped(key: str) -> dict:
    return yaml.safe_load((SPECPACK / "roles" / f"{key}.yaml").read_text(encoding="utf-8")) or {}


# ── the scripted model ─────────────────────────────────────────────────────────────────────

def _brief(n: int) -> dict:
    return next(b for b in EVAL["briefs"] if b["n"] == n)


def _agent(step_id, why, by, **more):
    """An agent step scoped to its own skill (an unscoped agent step is refused: its agent's
    whole holding cannot be proved read-only). The skill is one nobody holds: a missing grant."""
    more.setdefault("skills", [f"{step_id.replace('_', '-')}-skill"])
    return {"id": step_id, "agent": True, "instructions": f"{step_id.replace('_', ' ')}.",
            "proposed_by": by, "why": why, **more}


#: What the facilitator answers for each design brief: the steps its "Why" column names.
DESIGNS: dict[int, dict] = {
    17: {"name": "Loan scoring pipeline", "description": "Ingest, mask, score and watch.",
         "inputs": ["title", "instructions"],
         "steps": [
             _agent("ingest", "the daily feed", "chief_architect"),
             _agent("validate", "bad rows stop here", "chief_architect"),
             _agent("pii_scan", "mask PII before load", "security_reviewer",
                    skills=["pii-scanning"]),
             _agent("transform", "shape for the model", "chief_architect"),
             _agent("score", "the risk model", "chief_architect"),
             {"id": "build", "capability": "build", "proposed_by": "chief_architect",
              "why": "the pipeline is code"},
             {"id": "acceptance", "capability": "acceptance", "proposed_by": "acceptance_agent",
              "why": "check it against the brief"},
             {"id": "security_review", "capability": "security_review",
              "proposed_by": "security_reviewer", "why": "regulated data"},
             {"id": "deploy", "capability": "deploy", "proposed_by": "pm",
              "why": "a person releases",
              "input": {"run_id": {"from_step": "build", "field": "code_task_run_id"}}},
             _agent("drift_monitor", "alert when the model drifts", "chief_architect",
                    skills=["drift-monitoring"]),
         ],
         "dissent": [{"seat": "pm", "point": "wanted a second spec review"}],
         "missing_grants": [{"step_id": "drift_monitor", "skill": "drift-monitoring",
                             "needs": "nobody watches models yet"}]},
    18: {"name": "Nightly vendor ETL", "description": "Ingest, reconcile, report.",
         "steps": [_agent("scheduled_ingest", "three SFTP drops nightly", "chief_architect"),
                   _agent("reconciliation", "the numbers must agree", "acceptance_agent"),
                   {"id": "report", "capability": "report", "proposed_by": "pm",
                    "why": "the reconciliation report"}]},
    19: {"name": "Mobile and backend release", "description": "Two builds, store review.",
         "inputs": ["title", "instructions"],
         "steps": [{"id": "build", "capability": "build", "proposed_by": "chief_architect",
                    "why": "the mobile app"},
                   {"id": "build_backend", "capability": "build", "proposed_by":
                    "chief_architect", "why": "the backend"},
                   {"id": "acceptance", "capability": "acceptance",
                    "proposed_by": "acceptance_agent", "why": "both builds against the brief"},
                   _agent("store_submission", "the app store reviews it", "pm"),
                   {"id": "release_approval", "capability": "release_approval",
                    "proposed_by": "pm", "why": "a person releases"}]},
    20: {"name": "Weekly content pipeline", "description": "Draft, legal, publish.",
         "inputs": ["title", "media_artifact_id"],
         "steps": [_agent("draft", "write the piece", "pm"),
                   {"id": "legal_review", "gate": {"question": "Legal approves this piece?"},
                    "proposed_by": "security_reviewer", "why": "legal must sign off"},
                   {"id": "social_publish", "capability": "social_publish",
                    "proposed_by": "pm", "why": "channel one"},
                   {"id": "social_publish_2", "capability": "social_publish",
                    "proposed_by": "pm", "why": "channel two"},
                   {"id": "social_publish_3", "capability": "social_publish",
                    "proposed_by": "pm", "why": "channel three"}]},
}

#: What the fork call answers for each fork brief.
FORKS: dict[int, dict] = {
    14: {"name": "Minor feature, reviewed", "add": [
        {"after": "acceptance", "step": {"id": "security_review",
                                         "capability": "security_review"},
         "why": "it touches login and sessions"}]},
    15: {"name": "Delivery with release notes", "add": [
        {"after": "acceptance", "step": {"id": "document", "capability": "document"},
         "why": "release notes on the docs site"}]},
    16: {"name": "Service with a load test", "add": [
        {"after": "acceptance", "step": {"id": "load_test", "agent": True,
                                         "skills": ["load_test"],
                                         "instructions": "Load-test before release."},
         "why": "must load-test before release"}]},
}


class Scripted:
    """A scripted model behind every seat and the facilitator. Asserts on EVERY call that no
    transaction is open in this context and no advisory lock is held in this database."""

    def __init__(self, engine, *, design=None, fork=None, cost=None, repair=None, boom=None,
                 writes=1500):
        self.engine, self.design, self.fork, self.cost = engine, design, fork, cost
        self.repair, self.boom, self.writes = repair, boom, writes
        self.calls: list[str] = []
        self.max_tokens: list = []

    def create_text_response(self, prompt, system_prompt=None, max_tokens=None):
        self.max_tokens.append(max_tokens)
        from boss_engine import db as boss_db

        assert boss_db.open_transactions() == (), "a model call inside a transaction"
        with self.engine.connect() as probe:
            held = probe.execute(text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "AND pid <> pg_backend_pid()")).scalar()
        assert held == 0, "a model call while an advisory lock is held"
        if self.boom:
            raise RuntimeError(self.boom)
        # Priced from its tokens at the default list price, as an unknown model is: 1500 output
        # tokens, within what each call is reserved for (MAX_OUTPUT_TOKENS).
        # An engine that takes max_tokens stops there, however much it would have written.
        wrote = min(self.writes, max_tokens) if max_tokens else self.writes
        usage = {"model": "scripted", "prompt_tokens": len(prompt) // 4,
                 "completion_tokens": wrote}
        if self.cost is not None:
            usage["cost_usd_micros"] = self.cost
        if "Copy the workflow below" in prompt:
            self.calls.append("fork")
            return "r", json.dumps(self.fork), usage
        if "Your workflow was refused" in prompt:
            self.calls.append("repair")
            return "r", json.dumps(self.repair if self.repair is not None else self.design), usage
        if system_prompt == wd.FACILITATOR_SYSTEM:
            self.calls.append("synthesis")
            return "r", json.dumps(self.design), usage
        which = "round2" if "proposed in round 1" in prompt else "round1"
        self.calls.append(which)
        return "r", (f"- {which}: keep the gates\n"
                     'GIST: {"headline": "keep the gates", "points": ["acceptance first"]}'), usage


# ── Postgres ────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def pg_engine():
    url = os.environ.get("BOSS_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not url:
        pytest.skip("DATABASE_URL must be set to a reachable postgres for these tests")
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url.split("://", 1)[1]
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        pytest.skip(f"postgres is not reachable: {exc.__class__.__name__}")
    from boss_engine.db import ensure_schema

    ensure_schema(engine)
    return engine


@pytest.fixture()
def settings():
    from boss_engine.config import get_settings

    return get_settings()


@pytest.fixture()
def project(pg_engine, monkeypatch):
    """A committed project with the cast, the standards a brief can fit and a seed; the scripted
    model is wired in by `script`. Removed afterwards."""
    from boss_engine.services import workflow_catalogue as wc

    monkeypatch.setattr(meeting_service, "kernel_meetings", lambda: False)
    suffix = uuid.uuid4().hex[:8]
    org, ws, pid = f"org_wd_{suffix}", f"ws_wd_{suffix}", f"p_wd_{suffix}"
    with pg_engine.begin() as conn:
        conn.execute(text("INSERT INTO orgs (id, name) VALUES (:i, 'T')"), {"i": org})
        conn.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:i, :o, 'T')"),
                     {"i": ws, "o": org})
        conn.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                          "VALUES (:i, :w, 'T', :i)"), {"i": pid, "w": ws})
        for key in CAST:
            spec = _shipped(key)
            conn.execute(text(
                "INSERT INTO roles (id, project_id, role_key, display_name, spec) "
                "VALUES (:id, :p, :k, :n, CAST(:s AS JSONB))"),
                {"id": f"role_{uuid.uuid4().hex[:16]}", "p": pid, "k": key,
                 "n": spec.get("display_name") or key, "s": json.dumps(spec, default=str)})
        wc.seed(conn, pid, actor="test", only=STANDARDS)
        conn.execute(text(
            "INSERT INTO project_seeds (project_id, kind, words, brief, picks, created_by) "
            "VALUES (:p, 'idea', 'w', '{}'::jsonb, '{}'::jsonb, 'test')"), {"p": pid})
    yield pid


def script(monkeypatch, model: Scripted):
    monkeypatch.setattr(wd, "_speakers", lambda *a, **k: (model, {}))
    return model


def _fit(n: int) -> dict:
    """The fit record Create keeps for eval brief n (decided on the server, as T7 does)."""
    from boss_engine.services.project_experience import add_project

    brief = _brief(n)
    return add_project.fit_from_hint(None, types.SimpleNamespace(
        dynamic_workflow_design=1, workflow_fit_reuse_threshold=80,
        workflow_fit_fork_threshold=55), "p", {"top": brief["scripted_fit"]},
        workflow_key=brief["expect_key"])


def drive(pg_engine, settings, run_id: str, limit: int = 12) -> dict:
    from boss_engine.services.jobs import JobLeaseService

    jobs = JobLeaseService(settings)
    out: dict = {}
    for _ in range(limit):
        out = meeting_service.advance_meeting_run(pg_engine, settings, jobs, run_id)
        if out.get("done"):
            break
    return out


def _start(pg_engine, settings, pid, n, monkeypatch=None, **kw):
    fit = kw.pop("fit", None) or _fit(n)
    with pg_engine.begin() as conn:
        return wd.convene(conn, settings, pid, mode=fit["verdict"], brief=_brief(n)["brief"],
                          fit=fit, actor="ceo", **kw)


def _run(pg_engine, run_id):
    with pg_engine.connect() as conn:
        return meeting_service.load_meeting_run(conn, run_id)


def _draft_row(pg_engine, run_or_draft_id):
    with pg_engine.connect() as conn:
        return dict(conn.execute(text(
            "SELECT * FROM workflow_design_drafts WHERE id = :i"),
            {"i": run_or_draft_id}).mappings().one())


def _refusals(spec):
    """The mandatory-gate problems a draft may not have: every one but a missing grant (a skill
    nobody holds is listed on the draft; publish and start refuse it until it is granted)."""
    return [p for p in guard.mandatory_gate_problems(spec) if p["field"] != "grant"]


def _grants(pg_engine, pid):
    with pg_engine.connect() as conn:
        return tuple(conn.execute(text(sql), {"p": pid}).scalar() for sql in (
            "SELECT count(*) FROM workflow_custom_steps WHERE project_id = :p",
            "SELECT count(*) FROM role_skills WHERE project_id = :p",
            "SELECT count(*) FROM role_mcp_servers WHERE project_id = :p",
            "SELECT count(*) FROM workflow_versions WHERE project_id = :p"))


def _seed_status(pg_engine, pid):
    with pg_engine.connect() as conn:
        picks = conn.execute(text("SELECT picks FROM project_seeds WHERE project_id = :p"),
                             {"p": pid}).scalar()
    return (picks or {}).get("designed_workflow")


# ── pure: splice, seats and caps ─────────────────────────────────────────────────────────────

def test_splice_keeps_every_base_step_and_edge_and_inserts_after_the_anchor():
    base = {"entry_step": "a", "steps": [
        {"id": "a", "kind": "capability", "binding": {"capability": "build"}, "next": ["b"]},
        {"id": "b", "kind": "capability", "binding": {"capability": "deploy"}, "next": [],
         "approval": {"approver_role": "release_manager"}}]}
    out = wd.splice(base, [("a", {"id": "x", "kind": "capability", "next": []}),
                           ("a", {"id": "b", "kind": "capability", "next": []})])
    assert [s["id"] for s in out["steps"]] == ["a", "x", "b_2", "b"]
    assert out["steps"][0]["next"] == ["x"] and out["steps"][1]["next"] == ["b_2"]
    assert out["steps"][2]["next"] == ["b"]
    assert out["steps"][3] == base["steps"][1], "a base step is kept exactly"
    with pytest.raises(ValueError):
        wd.splice(base, [("nope", {"id": "x"})])


def test_caps_stop_the_next_phase_on_time_calls_and_cost():
    design = {"caps": {"wall_clock_s": 600, "max_model_calls": 14,
                       "cost_usd_micros": 1_000_000},
              "started_at": "2999-01-01T00:00:00+00:00", "calls": 0, "cost_usd_micros": 0}
    assert wd.cap_reached(design, 6) is None
    assert wd.cap_reached({**design, "calls": 12}, 6)[0] == "model_calls"
    assert wd.cap_reached({**design, "calls": 13}, 1) is None, "14 calls are allowed"
    assert wd.cap_reached({**design, "calls": 6, "cost_usd_micros": 1_000_000}, 1)[0] == "cost"
    assert wd.cap_reached({**design, "started_at": "2000-01-01T00:00:00+00:00"}, 1)[0] == \
        "wall_clock"
    # 4 seats x 2 rounds + 2 specialists x 2 + 1 synthesis + 1 repair.
    assert wd.MAX_MODEL_CALLS == 4 * 2 + 2 * 2 + 1 + 1


def test_the_caps_are_the_designs_and_settings_override_them():
    got = wd.caps_for(None, None, types.SimpleNamespace(
        workflow_design_cost_cap_cents=50, workflow_design_wall_clock_s=99999,
        workflow_design_max_steps=40, workflow_design_max_rounds=1,
        workflow_design_max_seats=6))
    assert got["cost_usd_micros"] == 500_000 and got["wall_clock_s"] == 3600
    assert got["max_steps"] == 12 and got["max_rounds"] == 1 and got["max_model_calls"] == 14
    from boss_engine.config import Settings

    defaults = {k: Settings.model_fields[k].default for k in (
        "workflow_design_cost_cap_cents", "workflow_design_wall_clock_s",
        "workflow_design_max_steps", "workflow_design_max_rounds", "workflow_design_max_seats")}
    assert defaults == {"workflow_design_cost_cap_cents": 100, "workflow_design_wall_clock_s": 600,
                        "workflow_design_max_steps": 12, "workflow_design_max_rounds": 2,
                        "workflow_design_max_seats": 6}


def test_the_fit_record_says_what_is_being_designed_only_with_the_switch_on():
    fit = _fit(17)
    assert fit["verdict"] == "design" and fit["designing"] == "design"
    assert fit["outcome"] == "reuse" and "design meeting" in fit["note"]
    off = workflow_fit.record(fit["top"], {"verdict": "design", "best": "data_migration",
                                           "score": 48}, thresholds={"enabled": False},
                              runs="data_migration", names={})
    assert off["designing"] is None


# ── seats ───────────────────────────────────────────────────────────────────────────────────

def test_a_design_run_seats_agents_never_the_prd_panel(pg_engine, settings, project):
    def rank(*_a, **_k):
        return [{"role_key": "pm"}, {"role_key": "backend_engineer"}, {"role_key": "sre"},
                {"role_key": "docs_writer"}]

    with pg_engine.begin() as conn:
        keys = wd.seat_keys(conn, settings, project, "a data pipeline", rank=rank)
        assert keys == ["pm", "chief_architect", "acceptance_agent", "security_reviewer",
                        "backend_engineer", "sre"]
        assert wd.seat_keys(conn, settings, project, "x", max_seats=4, rank=rank)[4:] == []
        personas = meeting_service.run_personas(conn, project, keys,
                                                {"purpose": wd.PURPOSE})
        prd = meeting_service.resolve_roles(keys, meeting_service.load_role_map(conn, project))
    assert [p["key"] for p in personas] == keys, "every seat is the agent, in order"
    assert all(p["lens"] for p in personas)
    assert not set(meeting_service.DEFAULT_ROLE_KEYS) & {p["key"] for p in personas}
    # What the PRD panel's resolver would have done with the same keys: the fallback panel.
    assert {p["key"] for p in prd} != set(keys)


def test_the_specialists_come_from_the_t4_ranker_and_a_tie_seats_nobody(pg_engine, settings,
                                                                       project):
    with pg_engine.begin() as conn:
        keys = wd.seat_keys(conn, settings, project, "x", rank=lambda *a, **k: [])
    assert keys == ["pm", "chief_architect", "acceptance_agent", "security_reviewer"]


# ── the design meeting, end to end ───────────────────────────────────────────────────────────

def test_a_design_meeting_drafts_a_checked_unpublished_workflow(pg_engine, settings, project,
                                                                 monkeypatch):
    model = script(monkeypatch, Scripted(pg_engine, design=DESIGNS[17]))
    before = _grants(pg_engine, project)
    started = _start(pg_engine, settings, project, 17)
    assert started["mode"] == "design" and _seed_status(pg_engine, project)["status"] == "designing"
    assert model.calls == [], "convening asks no model"
    out = drive(pg_engine, settings, started["run_id"])
    assert out["outcome"] == "awaiting_approval", out
    run = _run(pg_engine, started["run_id"])
    seats = len(run["role_keys"])
    assert 4 <= seats <= 6
    assert model.calls == ["round1"] * seats + ["round2"] * seats + ["synthesis"]
    assert len(model.calls) <= 14
    design = run["state"]["design"]
    row = _draft_row(pg_engine, design["draft_id"])
    assert row["status"] == "pending" and row["origin"] == "designed"
    assert row["meeting_run_id"] == started["run_id"] and row["minutes_artifact_id"]
    assert row["model_calls"] == len(model.calls) and row["prompt_version"] == wd.PROMPT_VERSION
    spec = row["spec"]
    ids = [s["id"] for s in spec["steps"]]
    assert set(_brief(17)["design_must_hold"]) <= set(ids) and len(ids) <= 12
    assert _refusals(spec) == []
    assert spec[guard.MARKER]["origin"] == "designed" and spec[guard.MARKER]["risk"]
    # Every step: who proposed it and why; the dissent; what needs a grant (never granted).
    draft = design["draft"]
    by = {r["step_id"]: r for r in draft["rationale"]}
    assert set(by) == set(ids)
    assert by["pii_scan"]["proposed_by"] == "security_reviewer" and by["pii_scan"]["why"]
    assert draft["dissent"] == [{"seat": "pm", "point": "wanted a second spec review"}]
    missing = {(m["step_id"], m.get("skill")) for m in draft["missing_grants"]}
    assert ("drift_monitor", "drift-monitoring") in missing and ("pii_scan", "pii-scanning") in missing
    assert all(m["suggest"] == "draft_custom_step" for m in draft["missing_grants"])
    assert set(draft["staffing"]) == set(ids), "every step is staffed (T4, by rule)"
    # Stored unpublished: a draft definition the library does not list, no version, no grant.
    from boss_engine.services import workflows

    with pg_engine.connect() as conn:
        definition = conn.execute(text("SELECT status, namespace, active_version_id FROM "
                                       "workflow_definitions WHERE id = :d"),
                                  {"d": row["workflow_definition_id"]}).mappings().one()
        listed = {d["id"] for d in workflows.list_definitions(conn, project,
                                                              namespace="product")}
        artifact = conn.execute(text("SELECT content FROM artifacts WHERE id = :a"),
                                {"a": row["design_artifact_id"]}).scalar()
    assert definition["status"] == "draft" and definition["active_version_id"] is None
    assert row["workflow_definition_id"] not in listed
    assert artifact["steps_rationale"] and artifact["diff_vs_nearest"]["added"]
    assert artifact["nearest_standard"].startswith("data_migration@")
    assert _grants(pg_engine, project) == before, "no custom step, grant or version was made"
    status = _seed_status(pg_engine, project)
    assert status["status"] == "awaiting_approval" and status["fallback"] == "data_migration"
    # The meeting is in the Meetings view, with its seats and what it produced.
    from boss_engine.services.meeting_rooms import meeting_room_items

    with pg_engine.connect() as conn:
        item = meeting_room_items(conn, project, only_id=started["run_id"])[0]
    assert item["role_keys"] == run["role_keys"] and item["prd_state"] == "not_a_prd"
    assert item["workflow_design"]["steps_rationale"] and item["round1"] and item["round2"]


def test_the_same_brief_twice_while_it_runs_is_one_design(pg_engine, settings, project,
                                                         monkeypatch):
    script(monkeypatch, Scripted(pg_engine, design=DESIGNS[18]))
    first = _start(pg_engine, settings, project, 18)
    again = _start(pg_engine, settings, project, 18)
    assert again["duplicate_of"] == first["run_id"]


def test_one_round_when_the_rounds_cap_is_one(pg_engine, settings, project, monkeypatch):
    model = script(monkeypatch, Scripted(pg_engine, design=DESIGNS[18]))
    monkeypatch.setattr(wd, "caps_for", lambda *a, **k: _caps(max_rounds=1))
    out = drive(pg_engine, settings, _start(pg_engine, settings, project, 18)["run_id"])
    assert out["outcome"] == "awaiting_approval" and "round2" not in model.calls


# ── caps and fallbacks ──────────────────────────────────────────────────────────────────────

def _caps(**over):
    return {"cost_usd_micros": 1_000_000, "wall_clock_s": 600, "max_steps": 12, "max_rounds": 2,
            "max_seats": 6, "max_model_calls": 14, "repairs": 1, **over}


def test_each_call_is_reserved_before_it_is_made_and_spend_stays_under_the_cap(
        pg_engine, settings, project, monkeypatch):
    """Review M1: round 1 cannot overspend — the phase's calls are reserved at their bound
    (prompt + MAX_OUTPUT_TOKENS at list price) before any is made."""
    model = script(monkeypatch, Scripted(pg_engine, design=DESIGNS[17]))
    monkeypatch.setattr(wd, "caps_for", lambda *a, **k: _caps(cost_usd_micros=120_000))
    started = _start(pg_engine, settings, project, 17)
    out = drive(pg_engine, settings, started["run_id"])
    assert out["outcome"] == "fell_back"
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    assert design["caps_hit"] == ["cost"] and "cost cap" in design["fallback_reason"]
    assert design["cost_usd_micros"] <= 120_000, design["cost_usd_micros"]
    assert "synthesis" not in model.calls and len(model.calls) <= len(design["seats"])
    row = _draft_row(pg_engine, design["draft_id"])
    assert row["status"] == "fell_back" and row["spec"] is None
    assert row["cost_usd_micros"] <= 120_000
    assert row["workflow_definition_id"] is None and row["fallback_workflow"] == "data_migration"
    status = _seed_status(pg_engine, project)
    assert status["status"] == "fell_back" and "data_migration" in status["message"]
    assert _run(pg_engine, started["run_id"])["status"] == "completed", "never a failed project"
    # A cap too small for even the first phase spends nothing at all.
    model2 = script(monkeypatch, Scripted(pg_engine, design=DESIGNS[18]))
    monkeypatch.setattr(wd, "caps_for", lambda *a, **k: _caps(cost_usd_micros=1_000))
    out = drive(pg_engine, settings, _start(pg_engine, settings, project, 18)["run_id"])
    assert out["outcome"] == "fell_back" and model2.calls == []


def test_a_full_meeting_at_the_default_cap_spends_under_it(pg_engine, settings, project,
                                                           monkeypatch):
    script(monkeypatch, Scripted(pg_engine, design=DESIGNS[17]))
    started = _start(pg_engine, settings, project, 17)
    assert drive(pg_engine, settings, started["run_id"])["outcome"] == "awaiting_approval"
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    assert design["cost_usd_micros"] <= design["caps"]["cost_usd_micros"] == 1_000_000


def test_the_bound_of_a_call_never_prices_below_the_default(monkeypatch):
    from boss_engine.services.openai_adapter import DEFAULT_PRICE

    class Free:
        model = "some-local-model-priced-at-zero"

    bound = wd.call_bound(Free(), 3000, wd.MAX_OUTPUT_TOKENS["seat"])
    assert bound >= int(1001 * DEFAULT_PRICE[0] + wd.MAX_OUTPUT_TOKENS["seat"] * DEFAULT_PRICE[1])


def test_the_wall_clock_cap_falls_back(pg_engine, settings, project, monkeypatch):
    model = script(monkeypatch, Scripted(pg_engine, design=DESIGNS[17]))
    started = _start(pg_engine, settings, project, 17)
    with pg_engine.begin() as conn:
        conn.execute(text(
            "UPDATE meeting_runs SET state = jsonb_set(state, '{design,started_at}', "
            "to_jsonb('2000-01-01T00:00:00+00:00'::text)) WHERE id = :i"),
            {"i": started["run_id"]})
    out = drive(pg_engine, settings, started["run_id"])
    assert out["outcome"] == "fell_back" and model.calls == []
    assert _run(pg_engine, started["run_id"])["state"]["design"]["caps_hit"] == ["wall_clock"]


def test_thirteen_steps_get_one_repair_then_fall_back(pg_engine, settings, project,
                                                      monkeypatch):
    long = {**DESIGNS[18], "steps": [_agent(f"s{i}", "x", "pm") for i in range(13)]}
    model = script(monkeypatch, Scripted(pg_engine, design=long, repair=long))
    started = _start(pg_engine, settings, project, 18)
    out = drive(pg_engine, settings, started["run_id"])
    assert out["outcome"] == "fell_back"
    assert model.calls[-2:] == ["synthesis", "repair"] and len(model.calls) <= 14
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    assert "steps" in design["caps_hit"] and "12" in design["problems"][0]


def test_a_repair_that_fixes_the_draft_is_used(pg_engine, settings, project, monkeypatch):
    broken = {**DESIGNS[18], "steps": [_agent(f"s{i}", "x", "pm") for i in range(13)]}
    model = script(monkeypatch, Scripted(pg_engine, design=broken, repair=DESIGNS[18]))
    out = drive(pg_engine, settings, _start(pg_engine, settings, project, 18)["run_id"])
    assert out["outcome"] == "awaiting_approval" and model.calls[-1] == "repair"


def test_an_error_falls_back_and_never_fails_the_project(pg_engine, settings, project,
                                                         monkeypatch):
    script(monkeypatch, Scripted(pg_engine, design=DESIGNS[17], boom="provider exploded"))
    started = _start(pg_engine, settings, project, 17)
    out = drive(pg_engine, settings, started["run_id"])
    assert out["outcome"] == "fell_back"
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    assert design["caps_hit"] == ["error"] and "error" in design["fallback_reason"]


def test_a_draft_that_drops_a_mandatory_gate_is_refused_then_falls_back(pg_engine, settings,
                                                                        project, monkeypatch):
    unsafe = {**DESIGNS[17], "steps": [s for s in DESIGNS[17]["steps"]
                                       if s["id"] not in ("acceptance", "security_review")]}
    script(monkeypatch, Scripted(pg_engine, design=unsafe, repair=unsafe))
    started = _start(pg_engine, settings, project, 17)
    assert drive(pg_engine, settings, started["run_id"])["outcome"] == "fell_back"
    problems = " ".join(_run(pg_engine, started["run_id"])["state"]["design"]["problems"])
    assert "before release" in problems and "security review" in problems


# ── the fork ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("n", [14, 15, 16])
def test_a_fork_keeps_every_base_step_and_gate_and_adds_the_missing_one(pg_engine, settings,
                                                                       project, monkeypatch, n):
    if n == 16:
        real = workflow_fit.palette_keys
        monkeypatch.setattr(workflow_fit, "palette_keys", lambda *a, **k: real(*a, **k)
                            | {"load_test"})
    model = script(monkeypatch, Scripted(pg_engine, fork=FORKS[n]))
    fit = _fit(n)
    assert fit["verdict"] == "fork"
    started = _start(pg_engine, settings, project, n, fit=fit)
    out = drive(pg_engine, settings, started["run_id"])
    assert out["outcome"] == "awaiting_approval", _run(pg_engine, started["run_id"])["state"]
    assert model.calls == ["fork"], "one drafting call, no meeting"
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    row = _draft_row(pg_engine, design["draft_id"])
    base = design["nearest"]["spec"]
    spec = row["spec"]
    base_ids = [s["id"] for s in base["steps"]]
    ids = [s["id"] for s in spec["steps"]]
    assert [i for i in ids if i in base_ids] == base_ids, "every base step, in its order"
    added = FORKS[n]["add"][0]["step"]["id"]
    assert added in ids and ids.index(added) == ids.index("acceptance") + 1
    by_id = {s["id"]: s for s in spec["steps"]}
    for step in base["steps"]:
        assert by_id[step["id"]].get("approval") == step.get("approval"), step["id"]
    assert row["origin"] == "forked" and row["forked_from_version_id"] == \
        design["nearest"]["version_id"] and row["meeting_run_id"] is None
    assert spec[guard.MARKER]["base_gates"] and _refusals(spec) == []
    if n == 16:
        assert {m.get("skill") for m in design["draft"]["missing_grants"]} == {"load_test"}
    # A fork is not a meeting: the Meetings view does not list it.
    from boss_engine.services.meeting_rooms import meeting_room_items

    with pg_engine.connect() as conn:
        assert meeting_room_items(conn, project, only_id=started["run_id"]) == []


def test_a_fork_that_removes_a_base_gate_is_refused(pg_engine, settings, project, monkeypatch):
    fit = _fit(15)
    with pg_engine.begin() as conn:
        design = {"mode": "fork", "brief": "b", "risk": [], "caps": {"max_steps": 12},
                  "nearest": wd._nearest(conn, project, "standard_product_delivery")}
    out = wd.compile_fork(pg_engine, settings, project, FORKS[15], design)
    assert out["ok"], out["problems"]
    spec = out["spec"]
    spec["steps"] = [s for s in spec["steps"] if s["id"] != "spec_review"]
    for s in spec["steps"]:
        s["next"] = [t for t in s.get("next") or [] if t != "spec_review"] or \
            (["build"] if s["id"] == "meeting" else s.get("next"))
    problems = [p["detail"] for p in guard.mandatory_gate_problems(spec)]
    assert any("removes the spec_review gate from standard_product_delivery" in p
               for p in problems)
    assert fit["best"] == "standard_product_delivery"


def test_a_fork_whose_answer_is_unusable_gets_one_repair_then_falls_back(pg_engine, settings,
                                                                        project, monkeypatch):
    bad = {"add": [{"after": "no_such_step", "step": {"capability": "document"}}]}
    model = script(monkeypatch, Scripted(pg_engine, fork=bad, repair=bad))
    out = drive(pg_engine, settings, _start(pg_engine, settings, project, 15)["run_id"])
    assert out["outcome"] == "fell_back" and model.calls == ["fork", "repair"]


# ── Create's door ───────────────────────────────────────────────────────────────────────────

def test_create_starts_a_design_only_for_fork_or_design_with_the_switch_on(pg_engine, settings,
                                                                          project, monkeypatch):
    script(monkeypatch, Scripted(pg_engine, design=DESIGNS[18]))
    with pg_engine.begin() as conn:
        assert wd.begin_for_project(conn, settings, project, fit=_fit(1),
                                    brief=_brief(1)["brief"], actor="ceo") is None
        assert wd.begin_for_project(conn, settings, project, fit={**_fit(18), "switch": False},
                                    brief=_brief(18)["brief"], actor="ceo") is None
        assert wd.begin_for_project(conn, settings, project, fit=None, brief="x",
                                    actor="ceo") is None
        started = wd.begin_for_project(conn, settings, project, fit=_fit(18),
                                       brief=_brief(18)["brief"], actor="ceo")
    assert started and started["mode"] == "design" and started["job_id"]


def test_create_never_breaks_when_the_design_cannot_start(pg_engine, settings, project,
                                                          monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("no")

    monkeypatch.setattr(wd, "convene", boom)
    with pg_engine.begin() as conn:
        assert wd.begin_for_project(conn, settings, project, fit=_fit(17),
                                    brief=_brief(17)["brief"], actor="ceo") is None
        assert conn.execute(text("SELECT 1")).scalar() == 1, "the transaction is still usable"


# ── request_meeting: the purpose contract ───────────────────────────────────────────────────

def test_request_meeting_takes_the_workflow_design_purpose(pg_engine, settings, project,
                                                           monkeypatch):
    from contextlib import contextmanager

    from boss_engine.services.budget import BudgetGovernor
    from boss_engine.services.intake import CommandIntakeService
    from boss_engine.services.jobs import JobLeaseService
    from boss_engine.tools.builtin import build_default_registry

    tool = build_default_registry().get("request_meeting")
    assert "workflow_design" in tool.parameters["properties"]["purpose"]["enum"]

    @contextmanager
    def begin():
        with pg_engine.begin() as conn:
            yield conn

    ctx = types.SimpleNamespace(begin=begin, settings=settings, jobs=JobLeaseService(settings),
                                budget=BudgetGovernor(settings),
                                intake=CommandIntakeService(settings))
    out = tool.handler(ctx, project_id=project, actor="ceo",
                       args={"directive": _brief(19)["brief"], "purpose": "workflow_design"})
    assert out["purpose"] == "workflow_design"
    run = _run(pg_engine, out["meeting"]["run_id"])
    assert run["constraints"]["purpose"] == "workflow_design" and run["phase"] == "round1"
    assert run["role_keys"][:4] == ["pm", "chief_architect", "acceptance_agent",
                                    "security_reviewer"]


# ── the 20-brief eval set ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("brief", EVAL["briefs"], ids=lambda b: f"brief{b['n']}")
def test_each_eval_brief_gets_its_expected_outcome(pg_engine, settings, project, monkeypatch,
                                                  brief):
    n = brief["n"]
    extra = set(brief.get("palette_extra") or [])
    if extra:
        real = workflow_fit.palette_keys
        monkeypatch.setattr(workflow_fit, "palette_keys", lambda *a, **k: real(*a, **k) | extra)
    fit = _fit(n)
    assert fit["verdict"] == brief["expected"]
    model = script(monkeypatch, Scripted(pg_engine, design=DESIGNS.get(n), fork=FORKS.get(n)))
    before = _grants(pg_engine, project)
    with pg_engine.begin() as conn:
        started = wd.begin_for_project(conn, settings, project, fit=fit, brief=brief["brief"],
                                       actor="ceo")
    if brief["expected"] == "reuse":
        assert started is None and model.calls == []
        return
    assert started["mode"] == brief["expected"]
    out = drive(pg_engine, settings, started["run_id"])
    assert out["outcome"] == "awaiting_approval", (n, _run(pg_engine, started["run_id"])["state"]
                                                  ["design"].get("problems"))
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    spec = _draft_row(pg_engine, design["draft_id"])["spec"]
    ids = {s["id"] for s in spec["steps"]}
    assert _refusals(spec) == [], n
    assert len(model.calls) <= wd.MAX_MODEL_CALLS
    if brief["expected"] == "design":
        assert set(brief["design_must_hold"]) <= ids, n
    else:
        assert brief["scripted_fit"][0]["missing"][0] in ids or extra & ids, n
    if n in (17, 20):
        assert _grants(pg_engine, project) == before, "nothing granted, nothing published"
        for step in spec["steps"]:
            cap = (step.get("binding") or {}).get("capability")
            if cap in guard.RELEASE_CAPABILITIES:
                assert (step.get("approval") or {}).get("mode") != "auto", step["id"]


# ── review M2: a duplicate job, a crash between the call and the save, one finalize ──────────

def test_a_duplicate_job_never_makes_the_same_calls(pg_engine, settings, project, monkeypatch):
    model = script(monkeypatch, Scripted(pg_engine, design=DESIGNS[18]))
    started = _start(pg_engine, settings, project, 18)
    run = _run(pg_engine, started["run_id"])
    design = dict(run["state"]["design"])
    wd._reserve(pg_engine, run, design, [10])      # the other job holds round 1
    with pytest.raises(wd._Busy):
        wd._reserve(pg_engine, run, dict(run["state"]["design"]), [10])
    out = meeting_service.advance_meeting_run(pg_engine, settings,
                                              __import__("boss_engine.services.jobs", fromlist=[
                                                  "JobLeaseService"]).JobLeaseService(settings),
                                              started["run_id"])
    assert out.get("waiting") and model.calls == [], "the duplicate waits, it does not call"
    with pg_engine.connect() as conn:
        later = conn.execute(text(
            "SELECT count(*) FROM jobs WHERE kind = 'meeting.step' AND payload->>'run_id' = :r "
            "AND run_after > now() + interval '10 minutes'"), {"r": started["run_id"]}).scalar()
    assert later == 1, "it looks again once the claim could be stale"


def test_a_crash_between_the_call_and_the_save_counts_the_calls_and_finalizes_once(
        pg_engine, settings, project, monkeypatch):
    model = script(monkeypatch, Scripted(pg_engine, design=DESIGNS[18]))
    started = _start(pg_engine, settings, project, 18)
    real_save = wd._save

    def crash(*_a, **_k):
        raise RuntimeError("worker died after the calls")

    monkeypatch.setattr(wd, "_save", crash)
    with pytest.raises(RuntimeError):
        drive(pg_engine, settings, started["run_id"], limit=1)
    made = len(model.calls)
    assert made > 0
    monkeypatch.setattr(wd, "_save", real_save)
    # The job is retried at once: the claim is fresh, so it waits rather than calling again.
    out = drive(pg_engine, settings, started["run_id"], limit=1)
    assert out.get("waiting") and len(model.calls) == made
    # Once the claim is stale, its calls are counted as spent and the run goes on.
    with pg_engine.begin() as conn:
        conn.execute(text(
            "UPDATE meeting_runs SET state = jsonb_set(state, '{design,pending,at}', "
            "to_jsonb('2000-01-01T00:00:00+00:00'::text)) WHERE id = :i"),
            {"i": started["run_id"]})
    out = drive(pg_engine, settings, started["run_id"])
    assert out["done"]
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    assert design["calls"] >= len(model.calls), "every call made is counted"
    # Finalizing again (a duplicate finalize job) makes nothing new.
    with pg_engine.begin() as conn:
        again = wd.finalize(conn, settings, started["run_id"])
    assert again.get("already")
    with pg_engine.connect() as conn:
        rows = conn.execute(text("SELECT count(*) FROM workflow_design_drafts WHERE id = :d "
                                 "OR meeting_run_id = :r"),
                            {"d": design["draft_id"], "r": started["run_id"]}).scalar()
    assert rows == 1


def test_a_save_from_a_phase_that_already_moved_on_is_refused(pg_engine, settings, project,
                                                              monkeypatch):
    script(monkeypatch, Scripted(pg_engine, design=DESIGNS[18]))
    started = _start(pg_engine, settings, project, 18)
    run = _run(pg_engine, started["run_id"])
    design = dict(run["state"]["design"])
    wd._reserve(pg_engine, run, design, [10])
    stale = dict(design, pending={**design["pending"], "token": "someone-else"})
    assert wd._save(pg_engine, run, stale, dict(run["state"]), {"next": "round2"}) is False
    assert wd._save(pg_engine, run, design, dict(run["state"]), {"next": "round2"}) is True
    assert wd._save(pg_engine, run, dict(design, pending={"token": "x"}), dict(run["state"]),
                    {"next": "synthesis"}) is False, "the phase already moved on"


def test_a_fallback_that_cannot_finalize_still_leaves_designing(pg_engine, settings, project,
                                                                 monkeypatch):
    script(monkeypatch, Scripted(pg_engine, design=DESIGNS[17], boom="provider exploded"))

    def broken(*_a, **_k):
        raise RuntimeError("finalize broke")

    monkeypatch.setattr(wd, "finalize", broken)
    started = _start(pg_engine, settings, project, 17)
    out = drive(pg_engine, settings, started["run_id"])
    assert out["done"] and out["outcome"] == "fell_back"
    assert _seed_status(pg_engine, project)["status"] == "fell_back"
    assert _run(pg_engine, started["run_id"])["status"] == "failed"


# ── review M3: the switch and the project's limits ──────────────────────────────────────────

def test_the_switch_off_refuses_a_design_at_every_door(pg_engine, settings, project,
                                                       monkeypatch):
    monkeypatch.setattr(wd, "enabled", lambda *a, **k: False)
    with pg_engine.begin() as conn:
        with pytest.raises(wd.DesignRefused):
            wd.convene(conn, settings, project, mode="design", brief="a pipeline")
    from contextlib import contextmanager

    from boss_engine.tools.builtin import build_default_registry

    @contextmanager
    def begin():
        with pg_engine.begin() as conn:
            yield conn

    ctx = types.SimpleNamespace(begin=begin, settings=settings, jobs=None, budget=None,
                                intake=None)
    out = build_default_registry().get("request_meeting").handler(
        ctx, project_id=project, actor="ceo",
        args={"directive": "a pipeline", "purpose": "workflow_design"})
    assert out["ok"] is False and "off" in out["error"]


def test_the_project_limits_design_meetings_running_at_once(pg_engine, settings, project,
                                                            monkeypatch):
    script(monkeypatch, Scripted(pg_engine, design=DESIGNS[18]))
    with pg_engine.begin() as conn:
        for n in range(wd.MAX_RUNNING):
            wd.convene(conn, settings, project, mode="design", brief=f"pipeline number {n}")
        with pytest.raises(wd.DesignRefused):
            wd.convene(conn, settings, project, mode="design", brief="one more pipeline")


# ── review B1: a draft is published only by a person approving it ──────────────────────────

#: A design with nothing that needs a grant, so a person can approve it as it is.
PLAIN = {"name": "Plain release", "description": "Build, check, release.",
         "inputs": ["title", "instructions"],
         "steps": [{"id": "build", "capability": "build", "proposed_by": "chief_architect",
                    "why": "the app"},
                   {"id": "acceptance", "capability": "acceptance",
                    "proposed_by": "acceptance_agent", "why": "against the brief"},
                   {"id": "report", "capability": "report", "proposed_by": "pm", "why": "x"},
                   {"id": "release_approval", "capability": "release_approval",
                    "proposed_by": "pm", "why": "a person releases"}]}


def _drafted(pg_engine, settings, project, monkeypatch, n=19):
    script(monkeypatch, Scripted(pg_engine, design=PLAIN))
    started = _start(pg_engine, settings, project, n)
    assert drive(pg_engine, settings, started["run_id"])["outcome"] == "awaiting_approval"
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    return _draft_row(pg_engine, design["draft_id"])


def _approve(pg_engine, settings, project, row, actor="ceo"):
    """A person approves the draft on its card (T9: the one way a designed workflow publishes);
    returns the published version {id, version}."""
    from boss_engine.services import workflow_design_review as review
    from boss_engine.services.decisions import DecisionService
    from boss_engine.services.members import MemberDirectoryService

    with pg_engine.begin() as conn:
        MemberDirectoryService(settings).seed_default_members(conn, project)
        decision_id = review.raise_card(conn, settings, project, row["id"])
        DecisionService(settings).transition(conn, decision_id, action="approve", actor=actor,
                                             note=None)
        version_id = conn.execute(text(
            "SELECT published_version_id FROM workflow_design_drafts WHERE id = :i"),
            {"i": row["id"]}).scalar()
        return dict(conn.execute(text("SELECT id, version, spec FROM workflow_versions "
                                      "WHERE id = :v"), {"v": version_id}).mappings().one())


def test_a_draft_is_refused_by_every_publish_but_the_approval(pg_engine, settings, project,
                                                             monkeypatch):
    from boss_engine.services import workflows
    from boss_engine.tools.builtin import build_default_registry

    row = _drafted(pg_engine, settings, project, monkeypatch)
    definition_id = row["workflow_definition_id"]
    with pg_engine.connect() as conn:
        key = conn.execute(text("SELECT workflow_key FROM workflow_definitions WHERE id = :d"),
                           {"d": definition_id}).scalar()
    assert key.startswith("boss_draft_") and len(key) >= len("boss_draft_") + 16
    # The versions route's call, and the editor's: refused.
    with pg_engine.begin() as conn:
        with pytest.raises(workflows.WorkflowConflictError):
            workflows.publish_version(conn, project_id=project, definition_id=definition_id,
                                      spec=row["spec"], actor="ceo")
    # The chat agent's draft_workflow, naming the draft's key: refused.
    from contextlib import contextmanager

    @contextmanager
    def begin():
        with pg_engine.begin() as conn:
            yield conn

    ctx = types.SimpleNamespace(begin=begin, settings=settings)
    said = build_default_registry().get("draft_workflow").handler(
        ctx, project_id=project, actor="agent:pm",
        args={"workflow_key": key, "name": "x", "steps": [{"id": "r", "capability": "report"}]})
    assert said["ok"] is False and "approves" in said["error"]
    # An agent cannot approve it, and nobody publishes it without its approved card (T9); a
    # person approving the card can.
    with pg_engine.begin() as conn:
        with pytest.raises(wd.ApprovalRefused):
            wd.publish_approved_draft(conn, project, definition_id, actor="agent:pm",
                                      decision_id=str(row.get("decision_id") or "x"))
        with pytest.raises(wd.ApprovalRefused):
            wd.publish_approved_draft(conn, project, definition_id, actor="boss",
                                      decision_id=str(row.get("decision_id") or "x"))
    version = _approve(pg_engine, settings, project, row)
    assert version["version"] == 1
    with pg_engine.connect() as conn:
        status = conn.execute(text("SELECT status FROM workflow_definitions WHERE id = :d"),
                              {"d": definition_id}).scalar()
    assert status == "active" and _draft_row(pg_engine, row["id"])["status"] == "approved"


def test_a_spec_with_the_marker_stripped_is_still_gated(pg_engine, settings, project,
                                                        monkeypatch):
    from boss_engine.services import workflows

    row = _drafted(pg_engine, settings, project, monkeypatch)
    definition_id = row["workflow_definition_id"]
    version = _approve(pg_engine, settings, project, row)
    stripped = {k: v for k, v in row["spec"].items() if k != guard.MARKER}
    stripped["steps"] = [s for s in stripped["steps"] if s["id"] != "acceptance"]
    for s in stripped["steps"]:
        if s.get("next") == ["acceptance"]:
            s["next"] = ["report"]
    # A later publish of BOSS's workflow, by anyone, without the marker: still gated.
    with pg_engine.begin() as conn:
        with pytest.raises(workflows.WorkflowValidationError) as refused:
            workflows.publish_version(conn, project_id=project, definition_id=definition_id,
                                      spec=stripped, actor="ceo")
    assert "nothing checks the build" in str(refused.value)
    # A person's copy of it (forked_from) is still BOSS's: gated too.
    with pg_engine.begin() as conn:
        copy_def = workflows.create_definition(
            conn, project_id=project, workflow_key=f"copy_{uuid.uuid4().hex[:6]}",
            name=f"Copy {uuid.uuid4().hex[:6]}", description=None, actor="ceo",
            namespace="product", forked_from_version_id=version["id"])
        with pytest.raises(workflows.WorkflowValidationError):
            workflows.publish_version(conn, project_id=project, definition_id=copy_def["id"],
                                      spec=stripped, actor="ceo")
    # And at start: the stored version's marker stripped in place, the start still refuses.
    with pg_engine.begin() as conn:
        conn.execute(text("UPDATE workflow_versions SET spec = CAST(:s AS JSONB) WHERE id = :v"),
                     {"s": json.dumps(stripped), "v": version["id"]})
        with pytest.raises(workflows.WorkflowValidationError) as at_start:
            workflows.start_run(conn, project_id=project, actor="ceo",
                                input_data={"title": "t", "instructions": "i"},
                                dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                workflow_version_id=version["id"])
    assert "nothing checks the build" in str(at_start.value)


# ── re-review: a real per-call bound, MCP only by name, fail-closed tiers, a locked limit ─────

def test_every_design_call_carries_its_max_tokens_and_an_over_long_reply_is_capped(
        pg_engine, settings, project, monkeypatch):
    model = script(monkeypatch, Scripted(pg_engine, design=DESIGNS[17], writes=50_000))
    started = _start(pg_engine, settings, project, 17)
    assert drive(pg_engine, settings, started["run_id"])["outcome"] == "awaiting_approval"
    seats = [m for c, m in zip(model.calls, model.max_tokens) if c.startswith("round")]
    facilitator = [m for c, m in zip(model.calls, model.max_tokens) if c == "synthesis"]
    assert set(seats) == {wd.MAX_OUTPUT_TOKENS["seat"]}
    assert facilitator == [wd.MAX_OUTPUT_TOKENS["facilitator"]]
    design = _run(pg_engine, started["run_id"])["state"]["design"]
    assert design["cost_usd_micros"] <= design["caps"]["cost_usd_micros"]


def test_an_engine_that_cannot_be_capped_is_reserved_at_its_ceiling():
    class Cli:
        def create_text_response(self, prompt, system_prompt=None, model=None):
            return "r", "x", {}

    class OpenAiLike:
        def create_text_response(self, prompt, system_prompt=None, model=None,
                                 redact=False, max_tokens=None):
            return "r", "x", {"max_tokens": max_tokens}

    class Wrapper:  # a governed wrapper passes keywords on
        def __init__(self, inner):
            self._inner = inner

        def create_text_response(self, *a, **k):
            return self._inner.create_text_response(*a, **k)

    adapter, limit = wd.capped(Wrapper(Cli()), "seat")
    assert limit == wd.UNCAPPED_OUTPUT_CEILING
    adapter, limit = wd.capped(Wrapper(OpenAiLike()), "facilitator")
    assert limit == wd.MAX_OUTPUT_TOKENS["facilitator"]
    assert adapter.create_text_response("p")[2]["max_tokens"] == limit
    from boss_engine.services.meeting_service import Seat

    seat, limit = wd.capped(Seat(OpenAiLike()), "seat")
    assert limit == 2000 and seat.adapter.create_text_response("p")[2]["max_tokens"] == 2000
    assert wd.call_bound(Cli(), 3000, wd.UNCAPPED_OUTPUT_CEILING) > \
        wd.call_bound(Cli(), 3000, wd.MAX_OUTPUT_TOKENS["seat"]) * 10


def test_a_designed_workflows_agent_step_reaches_no_mcp_server_it_does_not_name(monkeypatch):
    from boss_engine.services import agent_steps, agents

    github = {"id": "mcp_gh", "name": "github"}
    monkeypatch.setattr(agents, "held_mcp_servers", lambda *a, **k: [github])
    # The agent holds the read-only skill AND a GitHub server: a designed step offers none.
    assert agent_steps.offered_servers(None, "p", "pm", None, only_named=True) == []
    assert agent_steps.offered_servers(None, "p", "pm", [], only_named=True) == []
    # Anyone else's workflow: as before, every server the agent holds.
    assert agent_steps.offered_servers(None, "p", "pm", None) == [github]
    import inspect

    from boss_engine.services import workflow_capability_runner as runner

    assert "mcp_only_named=_boss_made_run(connection, project_id, context)" in \
        inspect.getsource(runner._execute_step)


def test_a_run_of_a_designed_workflow_is_known_to_be_boss_made(pg_engine, settings, project,
                                                              monkeypatch):
    from boss_engine.services import workflow_capability_runner as runner
    from boss_engine.services import workflows

    row = _drafted(pg_engine, settings, project, monkeypatch)
    version = _approve(pg_engine, settings, project, row)
    with pg_engine.begin() as conn:
        run = workflows.start_run(conn, project_id=project, actor="ceo",
                                  input_data={"title": "t", "instructions": "i"},
                                  dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                  workflow_version_id=version["id"])
        standard = workflows.running_version(conn, project, "minor_feature")
        other = workflows.start_run(conn, project_id=project, actor="ceo",
                                    input_data={"title": "t", "instructions": "i",
                                                "directive": "d"},
                                    dedupe_key=f"dk_{uuid.uuid4().hex[:8]}",
                                    workflow_version_id=standard["version_id"])
        assert runner._boss_made_run(conn, project, {"run_id": run["id"]}) is True
        assert runner._boss_made_run(conn, project, {"run_id": other["id"]}) is False


def test_a_skill_with_no_declared_tier_is_not_read_only(monkeypatch):
    from boss_engine.services import skill_catalogue, workflow_custom_steps

    class Conn:
        def begin_nested(self):
            import contextlib

            return contextlib.nullcontext()

    monkeypatch.setattr(skill_catalogue, "entries",
                        lambda *a, **k: {"no-tier": {"risk_tier": None}, "reader": {"risk_tier": 0}})
    monkeypatch.setattr(workflow_custom_steps, "list_steps", lambda *a, **k: [])
    ctx = guard.gate_context(Conn(), "p")
    assert ctx["skills"]["no-tier"] > guard.READ_ONLY_TIER and ctx["skills"]["reader"] == 0


def test_concurrent_convenes_cannot_pass_the_running_limit(pg_engine, settings, project):
    import threading

    first = pg_engine.connect()
    tx = first.begin()
    for n in range(wd.MAX_RUNNING):
        wd.convene(first, settings, project, mode="design", brief=f"pipeline lock {n}")
    said: dict = {}

    def other():
        try:
            with pg_engine.begin() as conn:
                wd.convene(conn, settings, project, mode="design", brief="pipeline lock late")
            said["ok"] = True
        except wd.DesignRefused as refused:
            said["refused"] = str(refused)

    racer = threading.Thread(target=other)
    racer.start()
    racer.join(timeout=2)
    assert racer.is_alive(), "the second convene waits for the first's lock"
    tx.commit()
    first.close()
    racer.join(timeout=30)
    assert "refused" in said, said
