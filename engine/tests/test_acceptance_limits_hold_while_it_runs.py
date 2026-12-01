"""THE PROFILE'S LIMITS HOLD WHILE THE CHECK RUNS (review of #432, AA-L).

Measured only after the session, a lean 10-minute / $0.60 check (Incident Response: 5 minutes)
could run 40 commands × 120 s first. The session now stops AT the limit: no command starts and
no model is asked once the time or the spend is used, a command never gets more time than is
left, the commands it ran are kept, and the check reads not_met why=budget. And a step BOSS
placed itself (every standard, the upgrade, the suggestion) runs lean: it never waits on a
person.
"""
from __future__ import annotations


from boss_engine.services import workflow_catalogue as catalogue
from boss_engine.services.acceptance import placement, policy
from boss_engine.services.acceptance import session as asn

ITEMS = [{"n": 1, "id": "AC-1", "text": "GET /healthz returns 200"},
         {"n": 2, "id": "AC-2", "text": "make test passes"}]
PLAN = "RUN: make one\nRUN: make two\nRUN: make three\nRUN: make four"


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class _Sandbox:
    """Each command takes 100 s of the fake clock; records the timeout it was given."""

    def __init__(self, clock):
        self.clock, self.ran, self.head_sha, self.egress = clock, [], "abc1234", "loopback"
        self.record = asn.CommandRecord()

    def changed_since(self, _sha):
        return None

    def exec(self, cmd, timeout):
        self.ran.append((cmd, timeout))
        self.clock.now += 100

    def http(self, *_a, **kw):
        self.ran.append(("http", kw.get("timeout")))
        self.clock.now += 100


def _ask(cost_micros=0, judged=None):
    calls = []

    def ask(prompt):
        calls.append(prompt)
        return {"summary": PLAN if len(calls) == 1 else "AC-1: MET", "cost_usd_micros": cost_micros}
    ask.calls = calls
    return ask


def test_a_session_that_reaches_its_time_limit_stops_there_and_keeps_what_it_ran():
    clock = _Clock()
    sbx = _Sandbox(clock)
    ask = _ask()
    res = asn.run_session(sbx, items=ITEMS, ask=ask, changed_files=None, limit_seconds=250,
                          clock=clock)
    # 250 s: three commands start (0, 100, 200 s), the fourth never does, the judge is not asked.
    assert [c for c, _ in sbx.ran] == ["make one", "make two", "make three"]
    assert [t for _, t in sbx.ran] == [120, 120, 50]      # never more time than is left
    assert len(ask.calls) == 1
    assert res.stop and res.stop.startswith("budget: time limit")
    assert clock.now <= 250 + 100
    rec = policy.enforce_budget({"verdict": "met", "items": [], "counts": {}}, spent_usd=0,
                                budget_usd=0.6, elapsed_seconds=clock.now, budget_minutes=5,
                                exhausted="budget" in res.stop)
    assert rec["verdict"] == "not_met" and rec["why"] == "budget"


def test_a_session_that_reaches_its_spend_limit_runs_nothing_more():
    clock = _Clock()
    sbx = _Sandbox(clock)
    ask = _ask(cost_micros=700_000)                     # the plan alone costs $0.70
    res = asn.run_session(sbx, items=ITEMS, ask=ask, changed_files=None,
                          limit_usd_micros=600_000, clock=clock)
    assert sbx.ran == [] and len(ask.calls) == 1
    assert res.stop.startswith("budget: spend limit")


def test_without_limits_the_session_is_unchanged():
    clock = _Clock()
    sbx = _Sandbox(clock)
    ask = _ask()
    res = asn.run_session(sbx, items=ITEMS, ask=ask, changed_files=None, clock=clock)
    assert len(sbx.ran) == 4 and len(ask.calls) == 2 and res.stop is None


def test_the_job_hands_the_profiles_limits_to_the_session():
    import inspect

    src = inspect.getsource(asn.run_job)
    assert "limit_seconds=" in src and "limit_usd_micros=" in src


def test_a_step_boss_placed_never_raises_a_waiting_card():
    placed = [s for e in catalogue.CATALOGUE for s in e["steps"]
              if (s.get("binding") or {}).get("capability") == "acceptance"]
    assert len(placed) == len(placement.PLACEMENT)
    for step in placed:
        inputs = step["binding"]["inputs"]
        pol = policy.for_run(None, "", profile_override=inputs.get("profile"), step_inputs=inputs)
        assert pol.profile == "lean" and pol.on_not_met == "label", step["id"]
        for verdict, human in (("not_met", 0), ("met", 2), ("not_met", 3)):
            assert policy.action(verdict, pol, inputs.get("on_not_met"), human_open=human) \
                == "label", (step["id"], verdict)
    incident = next(e for e in catalogue.CATALOGUE if e["key"] == "incident_response")
    acc = next(s for s in incident["steps"] if s["id"] == "acceptance")
    assert acc["binding"]["inputs"]["on_not_met"] == "label"
    assert acc["binding"]["inputs"]["budget_minutes"] == 5
    # The suggestion BOSS offers is lean too; a person who wants Ask or Block picks it.
    spec = {"steps": [{"id": "build", "kind": "capability",
                       "binding": {"capability": "build", "inputs": {}}, "next": ["report"]},
                      {"id": "report", "kind": "capability",
                       "binding": {"capability": "report", "inputs": {}}, "next": []}]}
    found = placement.suggest(spec)
    acc = next(s for s in found["spec"]["steps"] if s["id"] == "acceptance")
    assert acc["binding"]["inputs"]["profile"] == "lean"
