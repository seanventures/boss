"""Final acceptance (main 65ada8f25) M2-M4, the unit half (the DB half is in
test_s5_agents_db.py).

M2  every attempt's real spend counts: the report appendix sums every attempt of every problem
    (retries after a refusal, Investigates), as the run header does.
M4  a step parked while its agents work is shown running, not "waiting to start".
"""
from __future__ import annotations

from boss_engine.vigil import pipeline as pl
from boss_engine.vigil.tasks import shown_status


def test_a_step_waiting_on_its_agents_is_shown_running():
    parked = {"waiting": {"kind": "agent_run", "reason": "waiting for 1 root-cause agent run"}}
    assert shown_status("ready", parked) == "running"
    assert shown_status("ready", {"waiting": {"kind": "budget_wait"}}) == "ready"
    assert shown_status("ready", {}) == "ready"
    assert shown_status("succeeded", parked) == "succeeded"


def test_the_report_counts_every_attempt_of_every_problem():
    verdicts = [{"cost": {"tokens": 10_000, "usd": 0.40}}]
    attempts = [
        # p1: a 429-refused run folded into the card's cost, then an Investigate
        {"problem_id": "p1", "cost": {"tokens": 90_000, "usd": 0.30}},
        {"problem_id": "p1", "cost": {"tokens": 70_000, "usd": 0.20}},
        {"problem_id": "p2", "cost": {"tokens": 40_000, "usd": 0.11}},
    ]
    got = pl.report_cost(verdicts, attempts)
    assert got["root_cause"]["problems"] == 2
    assert got["root_cause"]["tokens"] == 200_000
    assert got["tokens"] == 210_000 and abs(got["usd"] - 1.01) < 1e-9
