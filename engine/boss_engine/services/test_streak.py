"""A TEST GATE THAT FAILS ROUND AFTER ROUND GETS A DIAGNOSIS, NOT ANOTHER BLIND RETRY.

marquee-retail Stage A: `written_tests_pass` failed nine times in a row across the lineage
(fix rounds, repairs, retries), each attempt re-running the same brief against the same red
suite. The in-run test arbiter judges one round; nothing looked at the LINEAGE and asked the
question nine identical failures raise: is the test wrong, or the code — or the environment
(G22's refused loopback ports failed every attempt the same way)?

So before an attempt starts, `streak` counts how many consecutive attempts of the lineage (the
parent and its ancestors) failed the same test gate. At DIAGNOSE_AT the next attempt is a
DIAGNOSIS round: its brief opens with `diagnosis_brief` — reproduce, classify (test wrong / code
wrong / environment), record the verdict, and only then change the side that is wrong — and the
attempt is marked (`KEY`). At STOP_AT, BOSS's own automatic retries stop (RetryNeedsPerson): a
diagnosis already ran and the gate is still red, so the next attempt is a person's call.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

#: finalize_ctx key on a diagnosis attempt.
KEY = "diagnose_test_gate"
#: The test gates a streak is counted for.
TEST_GATES = ("written_tests_pass", "nothing_broke", "template_tests")
DIAGNOSE_AT = 3
STOP_AT = 6
#: How far back the lineage is walked.
MAX_WALK = 20


def _failing(run: Mapping[str, Any]) -> list[str]:
    from . import gate_truth

    # The run's OWN verdict (gate_truth); a carried `prior_failing_gates` is its parent's and
    # is counted on the parent, never twice.
    return gate_truth.failing_gates(run)


def streak(load: Callable[[str], Optional[Mapping[str, Any]]], run_id: str,
           prev: Optional[Mapping[str, Any]] = None) -> tuple[Optional[str], int]:
    """(gate, n): the test gate the newest attempts failed in a row, and how many times. A run
    that did not fail it ends the streak; (None, 0) when the newest attempt did not fail one."""
    node = prev if prev is not None else load(run_id)
    gate: Optional[str] = None
    n = 0
    for _ in range(MAX_WALK):
        if not node:
            break
        failing = _failing(node)
        hit = next((g for g in TEST_GATES if g in failing), None)
        if gate is None:
            if hit is None:
                return None, 0
            gate = hit
        if gate not in failing:
            break
        n += 1
        parent = str(((node.get("finalize_ctx") or {}) if isinstance(node.get("finalize_ctx"),
                                                                    Mapping) else {})
                     .get("parent_run_id") or "")
        if not parent:
            break
        node = load(parent)
    return gate, n


def diagnosis_brief(gate: str, n: int) -> str:
    return (
        f"## DIAGNOSIS FIRST — `{gate}` has failed {n} attempts in a row\n"
        "Do NOT retry the same fix blind. Before changing any code:\n"
        "1. Run the failing tests and read each failure (assertion, error, stack).\n"
        "2. Decide, per failing test, which side is wrong: TEST WRONG (it asserts something the "
        "brief does not ask for, or is over-specified), CODE WRONG (the behaviour is missing or "
        "broken), or ENVIRONMENT (the sandbox refuses it: a port, the network, a missing "
        "browser or service — the same failure whatever the code does).\n"
        "3. Write the verdict, one line per test with its evidence, at the top of your summary "
        "under `DIAGNOSIS:`.\n"
        "4. Only then fix the side that is wrong. For ENVIRONMENT, make the test use what the "
        "sandbox allows (for example a port in BOSS_SANDBOX_LOOPBACK_PORT_START..END) or say "
        "plainly that it cannot pass here — never weaken a correct test to make it green.")


__all__ = ["DIAGNOSE_AT", "KEY", "STOP_AT", "TEST_GATES", "diagnosis_brief", "streak"]
