"""Pre-work cost estimates (G10): priced from the cost ledger, judged by the budgets' own rules.

* The estimate comes from the project's past builds (low/expected/high per pipeline stage), and
  from the static pricing table when there is no history — never a live fetch.
* The budgets judge it with THEIR semantics: a warn threshold crossed warns; a hard stop the
  expected cost would pass refuses a fresh start in words, before any row is written.
* A created code task stores its estimate (`finalize_ctx.cost_estimate`), and once the run has
  settled the variance (estimate vs what it spent) is queryable.
"""
from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import cost_estimates as ce
from boss_engine.services import scoped_budgets as sb

URL = os.environ.get("BOSS_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL or "test" not in URL.lower(),
                                reason="needs BOSS_TEST_DATABASE_URL naming a disposable database")

DOLLAR = 1_000_000


@pytest.fixture(scope="module")
def eng():
    from boss_engine.db import ensure_schema

    engine = create_engine(URL, future=True)
    ensure_schema(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def world(eng):
    sb.reset_for_tests()
    sfx = uuid.uuid4().hex[:8]
    w = {"org": f"org_g10_{sfx}", "ws": f"ws_g10_{sfx}", "p": f"p_g10_{sfx}", "q": f"q_g10_{sfx}"}
    with eng.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'o')"), {"o": w["org"]})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, 'w')"),
                  {"w": w["ws"], "o": w["org"]})
        for p in (w["p"], w["q"]):
            c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                           "VALUES (:p, :w, :p, :p)"), {"p": p, "w": w["ws"]})
    yield w
    sb.reset_for_tests()


def _build(eng, project: str, stage_usd: dict[str, float], *, status: str = "completed",
           finalize_ctx: dict | None = None) -> str:
    """One past build with a model call per (stage, dollars)."""
    rid = f"crun_{uuid.uuid4().hex[:12]}"
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, status, phase, title, spec, state, "
            "finalize_ctx) VALUES (:i, :p, :s, 'done', 'past build', '{}'::jsonb, '{}'::jsonb, "
            "CAST(:fc AS JSONB))"),
            {"i": rid, "p": project, "s": status, "fc": json.dumps(finalize_ctx or {})})
        for stage, usd in stage_usd.items():
            c.execute(text(
                "INSERT INTO llm_calls (id, project_id, code_task_run_id, stage, "
                "cost_usd_micros) VALUES (:i, :p, :r, :st, :c)"),
                {"i": f"llmc_{uuid.uuid4().hex[:16]}", "p": project, "r": rid, "st": stage,
                 "c": int(usd * DOLLAR)})
    return rid


def _seed_history(eng, project: str) -> None:
    """Three settled builds, ~$2 each, spread over the real pipeline's stage names."""
    for usd in (1.5, 2.0, 2.5):
        _build(eng, project, {"plan": usd * 0.1, "implement": usd * 0.5, "review_code": usd * 0.2,
                              "acceptance_check": usd * 0.15, "deploy": usd * 0.05})


# ── estimation from seeded history ──────────────────────────────────────────────────────────

def test_estimate_from_seeded_history(eng, world):
    _seed_history(eng, world["p"])
    with eng.begin() as c:
        est = ce.estimate_work(c, None, world["p"], title="t", instructions="i",
                               install_scope=False)
    assert est["basis"] == "history" and est["scope"] == "project" and est["runs"] == 3
    assert 0 < est["low_usd_micros"] <= est["expected_usd_micros"] <= est["high_usd_micros"]
    # The median run is the $2 one.
    assert est["expected_usd_micros"] == pytest.approx(2 * DOLLAR, rel=0.01)
    # Every pipeline stage is reported, split by where the money really went.
    assert set(est["stages"]) == set(ce.STAGES)
    assert est["stages"]["build"]["expected_usd_micros"] > est["stages"]["plan"]["expected_usd_micros"]
    assert est["stages"]["deploy"]["expected_usd_micros"] > 0
    # The stage splits add back up to the whole (within rounding).
    total = sum(s["expected_usd_micros"] for s in est["stages"].values())
    assert total == pytest.approx(est["expected_usd_micros"], abs=len(ce.STAGES))


def test_thin_project_history_widens_to_the_install(eng, world):
    _seed_history(eng, world["p"])          # another project of the install
    with eng.begin() as c:
        est = ce.estimate_work(c, None, world["q"], install_scope=True)
    assert est["basis"] == "history" and est["scope"] == "install"


def test_every_recorded_stage_folds_into_a_reported_one():
    assert ce.stage_bucket("implement") == "build"
    assert ce.stage_bucket("write_tests") == "build"
    assert ce.stage_bucket("spec") == "plan"
    assert ce.stage_bucket("review_code") == "review"
    assert ce.stage_bucket("security_check") == "review"
    assert ce.stage_bucket("acceptance_check") == "acceptance"
    assert ce.stage_bucket("deploy") == "deploy"
    assert ce.stage_bucket("something_new") == "build"      # unknown work is build work
    assert ce.stage_bucket(None) == "build"


# ── the pricing-table fallback ──────────────────────────────────────────────────────────────

def test_pricing_fallback_when_no_history(eng, world):
    with eng.begin() as c:
        est = ce.estimate_work(c, None, world["q"], install_scope=False)
    assert est["basis"] == "pricing_table" and est["runs"] == 0
    assert 0 < est["low_usd_micros"] < est["expected_usd_micros"] < est["high_usd_micros"]
    assert set(est["stages"]) == set(ce.STAGES)
    assert all(s["expected_usd_micros"] > 0 for s in est["stages"].values())


def test_the_fallback_is_provider_generic_and_static():
    """Any provider's model prices from the one in-repo table; an unknown model still answers
    (the table's default rate) — nothing is fetched."""
    for model in ("claude-sonnet-4-5", "gpt-4o", "deepseek-chat", "totally-unknown-model"):
        est = ce.pricing_fallback(model=model)
        assert est["basis"] == "pricing_table"
        assert est["expected_usd_micros"] > 0
    # A dearer model prices higher than a cheaper one of another provider.
    assert (ce.pricing_fallback(model="claude-opus-4")["expected_usd_micros"]
            > ce.pricing_fallback(model="gpt-4o-mini")["expected_usd_micros"])


# ── the budget judgement (existing semantics) ───────────────────────────────────────────────

def _policy(eng, world, cap_usd: float, *, warn_pct: float = 0.8, hard_stop: bool = True):
    with eng.begin() as c:
        return sb.set_policy(c, org_id=world["org"], scope_type="project", scope_id=world["p"],
                             cap_usd_micros=int(cap_usd * DOLLAR), warn_pct=warn_pct,
                             hard_stop=hard_stop, actor="ceo")


def test_warning_when_the_estimate_crosses_the_warn_threshold(eng, world):
    _seed_history(eng, world["p"])          # ~$6 spent, expected ~$2
    _policy(eng, world, 30, warn_pct=0.2)   # warn at $6: ~6 + 2 crosses it; the $30 cap does not
    with eng.begin() as c:
        judged = ce.budget_judgement(c, None, world["p"], 2 * DOLLAR)
    assert judged["refusal"] is None
    assert judged["warning"] and judged["warning"]["kind"] == "scoped_warn_threshold"
    assert "warning threshold" in judged["warning"]["message"]


def test_hard_stop_refusal_when_the_cap_would_be_passed(eng, world):
    _seed_history(eng, world["p"])          # ~$6 spent
    _policy(eng, world, 7, hard_stop=True)  # $1 left; the expected ~$2 does not fit
    with eng.begin() as c:
        judged = ce.budget_judgement(c, None, world["p"], 2 * DOLLAR)
    assert judged["refusal"] and judged["refusal"]["kind"] == "scoped_hard_stop"
    assert "Refused" in judged["refusal"]["message"]
    # ... and the create hook refuses a FRESH start in those words, loudly.
    with eng.begin() as c:
        with pytest.raises(ce.EstimateRefused) as refused:
            ce.on_code_task_create(c, None, world["p"], title="t", instructions="i")
    assert "Refused" in str(refused.value)
    # A retry / continuation is running work finishing: never refused here, the judgement kept.
    with eng.begin() as c:
        est = ce.on_code_task_create(c, None, world["p"], title="t", instructions="i",
                                     fresh_start=False)
    assert est and est["budget"]["refusal"]["kind"] == "scoped_hard_stop"


def test_a_soft_policy_warns_and_never_refuses(eng, world):
    _seed_history(eng, world["p"])
    _policy(eng, world, 7, hard_stop=False)  # the same overrun, no hard stop
    with eng.begin() as c:
        judged = ce.budget_judgement(c, None, world["p"], 2 * DOLLAR)
    assert judged["refusal"] is None and judged["warning"] is not None


def test_a_pause_cap_warns_and_a_stop_cap_refuses(eng, world):
    """The project caps keep `at_limit`'s own meanings: pause = the work starts and waits at the
    cap (a warning); stop = nothing runs (a refusal)."""
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO budget_policies (id, scope_type, scope_id, daily_cap_usd_micros, "
            "monthly_cap_usd_micros, burst_cap_usd_micros_per_min) "
            "VALUES (:i, 'project', :p, :cap, 0, 0)"),
            {"i": f"bp_{uuid.uuid4().hex[:8]}", "p": world["p"], "cap": 5 * DOLLAR})
        c.execute(text(
            "INSERT INTO cost_receipts (id, project_id, category, skill_or_model_id, "
            "estimated_usd_micros, actual_usd_micros, status) "
            "VALUES (:i, :p, 'code_task', 'code_task:crun_past', :a, :a, 'settled')"),
            {"i": f"crcpt_{uuid.uuid4().hex[:8]}", "p": world["p"], "a": 4 * DOLLAR})
    with eng.begin() as c:                   # default at_limit is pause
        judged = ce.budget_judgement(c, None, world["p"], 2 * DOLLAR)
    assert judged["refusal"] is None
    assert judged["warning"] and judged["warning"]["kind"] == "cap_would_be_passed"
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO project_settings (project_id, key, value) VALUES (:p, :k, '\"stop\"') "
            "ON CONFLICT (project_id, key) DO UPDATE SET value = EXCLUDED.value"),
            {"p": world["p"], "k": "budget_at_limit"})
        judged = ce.budget_judgement(c, None, world["p"], 2 * DOLLAR)
    assert judged["refusal"] and judged["refusal"]["kind"] == "cap_stop"
    assert "Refused" in judged["refusal"]["message"]


# ── stored on create ────────────────────────────────────────────────────────────────────────

class _Jobs:
    settings = None

    def create_job(self, db, **kw):
        self.payload = kw.get("payload")
        return "job_test"


def test_the_estimate_is_stored_on_a_created_code_task(eng, world, monkeypatch):
    from boss_engine.identity import consent
    from boss_engine.services import code_task_service as cts

    _seed_history(eng, world["p"])
    monkeypatch.setattr(consent, "require_authority", lambda **kw: None)
    monkeypatch.setattr(cts, "start_delivery_workflow", lambda *a, **kw: None)
    with eng.begin() as c:
        run_id = cts.start_code_task(
            c, project_id=world["p"], task_id=None, title="Estimate me",
            instructions="Add a thing.", acceptance_criteria=[], test_commands=[],
            owner="o", repo="r", base_branch="main", finalize_ctx=None, jobs=_Jobs())
    with eng.begin() as c:
        fc = c.execute(text("SELECT finalize_ctx FROM code_task_runs WHERE id = :i"),
                       {"i": run_id}).scalar()
    est = (fc or {}).get("cost_estimate")
    assert est, "the created run stored no cost_estimate"
    assert est["basis"] == "history"
    assert est["low_usd_micros"] <= est["expected_usd_micros"] <= est["high_usd_micros"]
    assert set(est["stages"]) == set(ce.STAGES)
    assert "budget" in est            # the judgement travels with the estimate


def test_a_fresh_start_past_a_hard_stop_is_refused_at_create(eng, world, monkeypatch):
    from boss_engine.identity import consent
    from boss_engine.services import code_task_service as cts

    _seed_history(eng, world["p"])
    _policy(eng, world, 7, hard_stop=True)
    monkeypatch.setattr(consent, "require_authority", lambda **kw: None)
    monkeypatch.setattr(cts, "start_delivery_workflow", lambda *a, **kw: None)
    with eng.begin() as c:
        with pytest.raises(ValueError, match="Refused"):
            cts.start_code_task(
                c, project_id=world["p"], task_id=None, title="Too dear",
                instructions="Add a thing.", acceptance_criteria=[], test_commands=[],
                owner="o", repo="r", base_branch="main", finalize_ctx=None, jobs=_Jobs())
    with eng.begin() as c:            # refused BEFORE anything was written
        left = c.execute(text(
            "SELECT count(*) FROM code_task_runs WHERE project_id = :p AND title = 'Too dear'"),
            {"p": world["p"]}).scalar()
    assert left == 0


# ── estimate vs actual ──────────────────────────────────────────────────────────────────────

def test_variance_after_settlement(eng, world):
    est = {"basis": "history", "low_usd_micros": 1 * DOLLAR, "expected_usd_micros": 2 * DOLLAR,
           "high_usd_micros": 4 * DOLLAR}
    rid = _build(eng, world["p"], {"implement": 3.0}, status="completed",
                 finalize_ctx={"cost_estimate": est})
    with eng.begin() as c:            # the receipts came in: the run settled $3 of money
        c.execute(text(
            "INSERT INTO cost_receipts (id, project_id, category, skill_or_model_id, "
            "estimated_usd_micros, actual_usd_micros, status) "
            "VALUES (:i, :p, 'code_task', :k, :a, :a, 'settled')"),
            {"i": f"crcpt_{uuid.uuid4().hex[:8]}", "p": world["p"], "k": f"code_task:{rid}",
             "a": 3 * DOLLAR})
        out = ce.variance(c, world["p"], run_id=rid)
    assert out["summary"]["runs"] == 1
    row = out["runs"][0]
    assert row["run_id"] == rid and row["status"] == "completed"
    assert row["estimate"]["expected_usd_micros"] == 2 * DOLLAR
    assert row["actual_usd_micros"] == 3 * DOLLAR
    assert row["settled_usd_micros"] == 3 * DOLLAR
    assert row["variance_usd_micros"] == 1 * DOLLAR
    assert row["variance_ratio"] == pytest.approx(1.5)
    assert row["within_range"] is True      # $3 landed inside the $1–$4 range


def test_a_run_still_spending_is_not_judged(eng, world):
    rid = _build(eng, world["p"], {"implement": 1.0}, status="running",
                 finalize_ctx={"cost_estimate": {"expected_usd_micros": DOLLAR}})
    with eng.begin() as c:
        out = ce.variance(c, world["p"], run_id=rid)
    assert out["runs"] == []
