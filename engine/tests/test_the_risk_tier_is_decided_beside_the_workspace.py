"""THE RISK TIER IS DECIDED BESIDE THE WORKSPACE, ONCE PER LINEAGE (risk_decision, BOSSAPP-1513).

The typed risk decision was most of a build's "claimed -> first prompt" (6.5 s p50 of 7.8 s on
the laptop's recorded runs), paid again by every retry. These hold that:

  * the model is not asked when its answer cannot change the tier;
  * an attempt of the same lineage, asking the same question, reuses the model's answers (and
    re-derives the tier from them under its own profile); different words ask again;
  * the decision runs on its own thread with the build's context, and the build waits for it
    only when it needs the tier;
  * every path records `code_task.risk_tier_decided` with `by`, and a failure is the keyword tier.
"""
from __future__ import annotations

import threading
import time
from uuid import uuid4

from sqlalchemy import text

from boss_engine.services import risk_decision
from boss_engine.services.llm_telemetry import clear_llm_context, get_llm_context, set_llm_context
from boss_engine.services.pipeline_profiles import PROFILES, infer_risk_tier, risk_tier_outcomes
from boss_engine.services.typed_decisions import Decision, DecisionBatch

from ._ambient_support import eng, project  # noqa: F401

SPEC = {"title": "Add a CSV export to the orders page",
        "instructions": "Let a person download the orders table as CSV."}


class _Decider:
    def __init__(self, tier="1", sensitive="no", delay=0.0, fail=False):
        self.calls = 0
        self.tier, self.sensitive, self.delay, self.fail = tier, sensitive, delay, fail
        self.seen_run = None

    def __call__(self, _settings):
        return self

    def decide(self, context, questions):
        self.calls += 1
        self.seen_run = get_llm_context().get("run_id")
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("decider down")
        return DecisionBatch({"tier": Decision(self.tier, 0.9),
                              "sensitive": Decision(self.sensitive, 0.9)}, "fake", "fake", 0)


def _run(eng, project, *, root=None):  # noqa: F811
    rid = f"crun_rd_{uuid4().hex[:12]}"
    fctx = {"root_run_id": root} if root else {}
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, status, phase, title, spec, finalize_ctx) "
            "VALUES (:id, :p, 'running', 'queued', 't', '{}'::jsonb, CAST(:f AS jsonb))"),
            {"id": rid, "p": project, "f": __import__("json").dumps(fctx)})
    return rid, fctx


def _decided(eng, rid):  # noqa: F811
    with eng.begin() as c:
        return c.execute(text(
            "SELECT data FROM events WHERE entity_id = :r AND event_type = "
            "'code_task.risk_tier_decided'"), {"r": rid}).scalar()


def _decide(eng, project, rid, fctx, decider, spec=SPEC, profile="balanced"):  # noqa: F811
    return risk_decision.decide(eng, None, project_id=project, run_id=rid, spec=spec,
                                profile=PROFILES[profile], fctx=fctx, decider_factory=decider)


def test_no_model_is_asked_when_its_answer_cannot_change_the_tier(eng, project):  # noqa: F811
    spec = {**SPEC, "risk_tier": 1}
    rid, fctx = _run(eng, project)
    fctx["web_app_build"] = True      # the caller's intended tier wins outright
    d = _Decider()
    assert _decide(eng, project, rid, fctx, d, spec=spec) == 1
    assert d.calls == 0 and _decided(eng, rid)["by"] == "no_choice"
    # An explicit tier 1 a sensitive verdict could still raise: the model is asked.
    assert len(risk_tier_outcomes(spec, PROFILES["balanced"])) > 1


def test_an_attempt_of_the_same_lineage_reuses_the_answers(eng, project):  # noqa: F811
    first, f1 = _run(eng, project)
    d = _Decider(tier="2", sensitive="no")
    assert _decide(eng, project, first, f1, d) == 2 and d.calls == 1
    retry, f2 = _run(eng, project, root=first)
    again = _Decider(tier="0", sensitive="no")
    assert _decide(eng, project, retry, f2, again) == 2, "the lineage's answer, not a new one"
    assert again.calls == 0 and _decided(eng, retry)["by"] == "lineage"
    # Re-derived under this attempt's profile (lean caps at 1).
    lean, f3 = _run(eng, project, root=first)
    assert _decide(eng, project, lean, f3, again, profile="lean") == min(
        2, PROFILES["lean"].get("tier_cap", 3))
    # Different words are a different question.
    other, f4 = _run(eng, project, root=first)
    # (Not a sensitive change: a sensitive rule tier is the answer outright, no model asked.)
    _decide(eng, project, other, f4, again,
            spec={**SPEC, "instructions": "Let a person download the orders table as JSON."})
    assert again.calls == 1


def test_a_failed_decision_is_the_keyword_tier(eng, project):  # noqa: F811
    rid, fctx = _run(eng, project)
    got = _decide(eng, project, rid, fctx, _Decider(fail=True))
    assert got == infer_risk_tier(SPEC, PROFILES["balanced"])


def test_the_decision_runs_beside_the_build_with_its_context(eng, project, monkeypatch):  # noqa: F811
    rid, fctx = _run(eng, project)
    d = _Decider(tier="2", delay=0.5)   # the rule tier is the floor (video 2): SPEC is 2
    real = risk_decision.decide
    monkeypatch.setattr(risk_decision, "decide",
                        lambda *a, **k: real(*a, **{**k, "decider_factory": d}))
    set_llm_context(run_id=rid)
    try:
        started = time.monotonic()
        pending = risk_decision.start(eng, None, project_id=project, run_id=rid, spec=SPEC,
                                      profile=PROFILES["balanced"], fctx=fctx)
        assert time.monotonic() - started < 0.2, "starting it never waits for the model"
        assert pending.peek() is None and not pending.done()
        assert pending.tier() == 2 and pending.peek() == 2
    finally:
        clear_llm_context()
    assert d.seen_run == rid, "the decider ran under the build's own context"
    assert threading.active_count() >= 1


def test_the_pipeline_reads_the_tier_only_once_the_sandbox_is_ready():
    import inspect

    from boss_engine.services import governed_code_task_service as gov

    src = inspect.getsource(gov._run_governed_code_task)
    started = src.index("_risk_decision.start(")
    ready = src.index('_start_profile.mark("sandbox_ready", run_id)')
    read = src.index("risk_tier = _risk.tier()")
    assert started < src.index("sandbox.provision(") < ready < read
    # Nothing between the start and the read uses the tier itself.
    between = src[started:read]
    for use in ("risk_tier >=", "risk_tier <", "max(risk_tier", "risk_tier=risk_tier"):
        assert use not in between, use


def test_a_decider_that_hangs_never_holds_the_build(eng, project, monkeypatch):  # noqa: F811
    """Review of PR #394: past the wait the keyword tier stands (the profile's floor and an
    explicit tier included), the late answer is never used, and nothing late is recorded."""
    rid, fctx = _run(eng, project)
    release = threading.Event()
    timeouts = []

    def slow(wanted):
        release.wait(5)
        return 3 if wanted() else -1

    pending = risk_decision.RiskTierDecision(slow, lambda: 1, wait_seconds=0.2,
                                             on_timeout=timeouts.append)
    started = time.monotonic()
    assert pending.tier() == 1 and time.monotonic() - started < 2.0
    release.set()
    pending._thread.join(5)
    assert pending.tier() == 1 and pending.peek() == 1, "the late answer is never used"
    assert timeouts == [1]
    spec = {**SPEC, "risk_tier": 2}
    assert risk_decision._keyword_tier(spec, PROFILES["balanced"], {}) >= 2


def test_a_lost_record_never_changes_the_models_tier(eng, project, monkeypatch):  # noqa: F811
    """Review of PR #394: the model answered "sensitive"; a failed event write must not drop
    the build to the keyword tier."""
    from boss_engine.services import core

    rid, fctx = _run(eng, project)
    monkeypatch.setattr(core, "emit_event", lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("events table unavailable")))
    got = _decide(eng, project, rid, fctx, _Decider(tier="1", sensitive="yes"))
    from boss_engine.services.pipeline_profiles import model_risk_tier

    said = model_risk_tier(SPEC, PROFILES["balanced"], None,
                           answers={"tier": "1", "sensitive": "yes"})["tier"]
    assert got == said and got >= 2


def test_a_zombie_attempt_never_writes_the_start_profile(eng, project):  # noqa: F811
    """Review of PR #394: the profile write is fenced to the execution that owns the run."""
    import hashlib

    from boss_engine.services import start_profile

    rid, _ = _run(eng, project)
    with eng.begin() as c:
        c.execute(text("UPDATE code_task_runs SET owner_token = :t WHERE id = :r"),
                  {"t": hashlib.sha256(b"tok-current").hexdigest(), "r": rid})

    def written():
        with eng.begin() as c:
            return c.execute(text("SELECT state ? 'start_profile' FROM code_task_runs "
                                  "WHERE id = :r"), {"r": rid}).scalar()

    for token, expect in (("tok-zombie", False), ("tok-current", True)):
        start_profile.begin(rid)
        start_profile.mark("workspace_ready", rid)
        start_profile.finish(eng, rid, project, fencing_token=token)
        assert bool(written()) is expect, token
