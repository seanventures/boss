"""STEP 7 OF THE ONBOARDING CHAIN: A PRD IS TALKED THROUGH, REDRAFTED AND APPROVED BY VERSION.

On the chain's real API and worker (tests/e2e/gate/onboarding_chain.py), a PRD panel is convened
through POST /v1/meetings/prd ("Review the plan first", so a person approves its PRD). When its
PRD card is up, the Owner:

  1. asks a question on the PRD's thread: the author answers (the worker's `prd.turn` job, the
     e2e model stub as the project's model) and no new version is made;
  2. presses Request changes with a note: the PRD stays approvable on a fresh card while the
     author redrafts, then version 2 arrives on its own card with "what I changed and why";
  3. compares v1 and v2 section by section;
  4. approves version 1 — refused, v2 is the newest — then version 2: the PRD is pinned at v2
     and the build the approval starts carries exactly v2's text (its marker E2E-REDRAFT-V2).

Kept in its own module; the chain passes its own row/need/CheckFailed (the chain runs as
__main__, so importing it here would record rows into a second copy of its results).
"""
from __future__ import annotations

import time
from typing import Any, Callable

DIRECTIVE = "Add e2e_feature: answer() returns 42 and label(value) returns 'e2e:' + value."
NOTE = "label() should trim its value first, so ' x ' and 'x' give the same label"
MARK = "E2E-REDRAFT-V2"


def _wait(fn, what: str, timeout: float, fail: type, every: float = 1.0) -> Any:
    deadline = time.time() + timeout
    last: Any = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(every)
    raise fail(f"{what} did not happen within {int(timeout)}s (last: {str(last)[:200]})")


def step7(self: Any, *, row: Callable, need: Callable, fail: type, project: str,
          timeout: float) -> None:
    PROJECT = project  # noqa: N806

    def wait(fn, what: str, t: float = timeout) -> Any:
        return _wait(fn, what, t, fail)

    w = self.w
    f: dict[str, Any] = {}
    self.facts["7"] = f

    def view(decision_id: str) -> dict:
        return w.call("GET", f"/v1/decisions/{decision_id}/prd-iteration")

    def settled(decision_id: str) -> dict | None:
        v = view(decision_id)
        return None if v.get("busy") else v

    try:
        f["start"] = w.one("SELECT now()")
        convened = w.call("POST", "/v1/meetings/prd", {
            "project_id": PROJECT, "directive": DIRECTIVE,
            "constraints": {"spec_approval": "person", "compact": "true"}})
        f["task"] = convened.get("task_id")
        f["card"] = card = wait(lambda: w.one(
            "SELECT d.id FROM decisions d WHERE d.project_id = :p AND d.status = 'pending' "
            "AND d.created_at >= :t AND d.recommendation->>'tool' = 'publish_document' "
            "ORDER BY d.created_at DESC LIMIT 1", p=PROJECT, t=f["start"]), "the PRD card")
        f["v1"] = view(card)
        w.call("POST", f"/v1/decisions/{card}/prd-iteration/messages",
               {"body": "Why does answer() return 42?", "wants": "discuss"})
        f["after_question"] = wait(lambda: settled(card), "the author's answer")
        w.call("POST", f"/v1/decisions/{card}/revise", {"note": NOTE})
        f["held"] = view(card)["prd"]["card"]
        f["after_redraft"] = wait(lambda: (lambda v: v if v.get("current_version") == 2
                                            and not v.get("busy") else None)(view(card)),
                                   "version 2")
        f["diff"] = w.call("GET", f"/v1/decisions/{card}/prd-iteration/diff",
                           from_version=1, to_version=2)
        from e2e.harness.client import ApiError

        try:
            w.call("POST", f"/v1/decisions/{card}/prd-iteration/approve", {"version": 1})
            f["old_refused"] = None
        except ApiError as exc:
            f["old_refused"] = (exc.status, str(exc)[:300])
        f["approved"] = w.call("POST", f"/v1/decisions/{card}/prd-iteration/approve",
                               {"version": 2})
        f["approved_card"] = w.q("SELECT recommendation->'args'->>'markdown' AS md FROM decisions "
                                 "WHERE id = :d", d=f["approved"]["decision_id"])
        f["build"] = wait(lambda: w.one(
            "SELECT id FROM code_task_runs WHERE project_id = :p AND created_at >= :t AND "
            "CAST(row_to_json(code_task_runs) AS TEXT) LIKE :m LIMIT 1",
            p=PROJECT, t=f["start"], m=f"%{MARK}%"), "a build from version 2", 120)
    except Exception as exc:  # noqa: BLE001
        f["stopped"] = f"step 7 stopped: {exc}"[:400]

    def answered() -> str:
        f7 = self.need_facts("7", "v1", "after_question")
        need(f7["v1"]["current_version"] == 1, f"the PRD opened at v{f7['v1']['current_version']}")
        msgs = f7["after_question"]["messages"]
        need([m["author_kind"] for m in msgs] == ["person", "agent"], f"thread: {msgs}")
        need(msgs[1]["status"] == "done" and msgs[1]["kind"] == "reply" and msgs[1]["body"],
             f"the author's turn: {msgs[1]}")
        need(f7["after_question"]["current_version"] == 1, "a question made a new version")
        return msgs[1]["body"][:100]

    def redrafted() -> str:
        f7 = self.need_facts("7", "held", "after_redraft")
        need(f7["held"]["version"] == 1 and f7["held"]["status"] == "pending",
             f"while the author wrote, the open card was {f7['held']}")
        v = f7["after_redraft"]
        v2 = v["versions"][1]
        need(MARK in v2["markdown"] and "Requested Changes" not in v2["markdown"],
             "version 2 is not the author's redraft")
        need(v2["change_note"].strip(), "version 2 has no 'what I changed and why'")
        need(v["prd"]["card"]["version"] == 2 and v["prd"]["card"]["id"] != f7["held"]["id"],
             f"version 2's card: {v['prd']['card']}")
        return f"v2 on {v['prd']['card']['id']}: {v2['change_note'][:80]}"

    def compared() -> str:
        f7 = self.need_facts("7", "diff")
        changed = [s["heading"] for s in f7["diff"]["sections"] if s["status"] == "changed"]
        need("Requirements" in changed, f"changed sections: {changed}")
        return f"changed: {', '.join(changed)}"

    def approved_pins() -> str:
        f7 = self.need_facts("7", "approved", "approved_card", "build")
        need(f7["old_refused"] and f7["old_refused"][0] == 409, f"approving v1: {f7['old_refused']}")
        need(f7["approved"]["approved_version"] == 2, f"approved: {f7['approved']}")
        need(MARK in (f7["approved_card"][0]["md"] or ""), "the approved card is not v2's text")
        return f"v2 approved; build {f7['build']} carries it"

    row("7.prd_iteration.question_answered", answered)
    row("7.prd_iteration.request_changes_redrafts", redrafted)
    row("7.prd_iteration.versions_compare", compared)
    row("7.prd_iteration.approve_pins_the_version", approved_pins)
