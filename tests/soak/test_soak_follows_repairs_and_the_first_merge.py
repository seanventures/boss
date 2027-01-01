"""The soak judges a build by where its repair chain ended, and gets past the first merge as a person does.

Cloud soak 2026-12-30 (PR #660's thread):
  run 4: five builds counted "failed" were attempts that ended `blocked` with "the repair
         continued in crun_…"; every continuation completed. The driver polled only the first
         attempt, and the preview cycler, fed only `ok` builds, never ran.
  run 3: on a fresh install every build after the first was refused (AR-54, `app_missing`) until
         the owner approved the first build's merge card.

Now a blocked attempt is followed to its terminal attempt (the API's structured `continued_in`
first, the run's `review_repair_next_run` next, the error's words only on an older install), and
a refusal that names its merge card is `parked` while the local owner approves that card once.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from soak_harness.driver import Driver, PreviewCycler, classify, merge_card_of, next_attempt  # noqa: E402

PROJECT = "soak-harness"


def _blocked(run_id: str, nxt: str, *, structured: str = "api") -> dict:
    run = {"id": run_id, "status": "blocked", "phase": "done",
           "error": f"Blocked: this attempt failed its checks; the repair continued in {nxt}.",
           "finalize_ctx": {"failure_class": "recoverable", "reason_code": "tests_failed"}}
    if structured == "api":
        run["continued_in"] = {"run_id": nxt, "attempt": 2, "last_run_id": nxt,
                               "last_status": "running", "outcome": "still working"}
        run["finalize_ctx"]["review_repair_next_run"] = nxt
    elif structured == "fctx":
        run["finalize_ctx"]["review_repair_next_run"] = nxt
    return run


class ChainApi:
    """An install whose runs answer from a table; starts get fresh ids."""

    principal = "usr_owner"
    auth_lost = False
    mode = "owner-session"

    def __init__(self, runs: dict[str, dict]):
        self.runs = runs
        self.gets: list[str] = []
        self.posts: list[tuple[str, dict]] = []

    def get(self, path, **_):
        run_id = path.rsplit("/", 1)[-1]
        self.gets.append(run_id)
        run = self.runs.get(run_id)
        return (200, dict(run)) if run else (404, None)

    def post(self, path, body=None, **_):
        self.posts.append((path, body))
        return 200, {"id": path.split("/")[3] if path.startswith("/v1/decisions/") else "x"}


def _driver(api, rows):
    d = Driver(api, rows.append, project=PROJECT, concurrency=1, poll=0)
    d.repo_owner, d.repo_name = "local_soak-harness", "lumen-market"
    return d


def _track(d: Driver, run_id: str) -> None:
    d.inflight[run_id] = {"run_id": run_id, "tag": "soak-1", "t0": time.monotonic(), "started_at": "t",
                          "max_rank": -1, "phases": [], "regressed": False,
                          "current": run_id, "chain": [run_id]}


def _drain(d: Driver, limit: int = 10) -> list[dict]:
    done: list[dict] = []
    for _ in range(limit):
        done += d.poll_once()
        if not d.inflight:
            break
    return done


# -- where the next attempt is -------------------------------------------------------------------

def test_the_next_attempt_comes_from_the_structured_field_first_and_words_last():
    assert next_attempt(_blocked("crun_a", "crun_b")) == "crun_b"
    assert next_attempt(_blocked("crun_a", "crun_b", structured="fctx")) == "crun_b"
    # an older install: no structured field at all, only the words
    assert next_attempt(_blocked("crun_a", "crun_b", structured="none")) == "crun_b"
    # the API said there is no continuation: words are never read over it
    said_none = {**_blocked("crun_a", "crun_b", structured="none"), "continued_in": None}
    assert next_attempt(said_none) == ""
    # the furthest attempt the API knows is where the driver goes
    far = _blocked("crun_a", "crun_b")
    far["continued_in"]["last_run_id"] = "crun_c"
    assert next_attempt(far) == "crun_c"
    assert next_attempt({"id": "x", "status": "completed"}) == ""
    assert next_attempt(None) == ""


# -- a blocked attempt whose repair completed is a completed build ---------------------------------

def test_a_blocked_attempt_whose_continuation_completes_counts_ok_and_feeds_the_preview_cycler():
    api = ChainApi({
        "crun_a": _blocked("crun_a", "crun_b"),
        "crun_b": {"id": "crun_b", "status": "running", "phase": "repair", "finalize_ctx": {},
                   "continued_in": None},
    })
    rows: list[dict] = []
    d = _driver(api, rows)
    _track(d, "crun_a")
    assert d.poll_once() == []                      # blocked is not the outcome: it follows
    assert d.inflight["crun_a"]["current"] == "crun_b"
    assert d.poll_once() == []                      # the repair is still running
    api.runs["crun_b"] = {"id": "crun_b", "status": "completed", "phase": "done",
                          "finalize_ctx": {}, "continued_in": None}
    done = _drain(d)
    assert len(done) == 1
    out = done[0]
    assert out["class"] == "ok" and out["status"] == "completed", out
    assert out["run_id"] == "crun_a" and out["final_run_id"] == "crun_b"
    assert out["chain"] == ["crun_a", "crun_b"]

    cycler = PreviewCycler(api, d, rows.append)
    cycler.note(out)
    assert cycler.completed == ["crun_b"], "the preview is of the attempt that passed"


def test_a_chain_followed_by_the_words_alone_still_reaches_its_end():
    api = ChainApi({
        "crun_a": _blocked("crun_a", "crun_b", structured="none"),
        "crun_b": _blocked("crun_b", "crun_c", structured="none"),
        "crun_c": {"id": "crun_c", "status": "completed", "phase": "done", "finalize_ctx": {}},
    })
    d = _driver(api, [])
    _track(d, "crun_a")
    out = _drain(d)[0]
    assert out["class"] == "ok" and out["chain"] == ["crun_a", "crun_b", "crun_c"]


def test_a_chain_ending_in_failure_counts_as_failed():
    api = ChainApi({
        "crun_a": _blocked("crun_a", "crun_b"),
        "crun_b": {"id": "crun_b", "status": "failed", "phase": "done", "continued_in": None,
                   "error": "tests failed after three repair rounds",
                   "finalize_ctx": {"failure_class": "terminal", "reason_code": "tests_failed"}},
    })
    rows: list[dict] = []
    d = _driver(api, rows)
    _track(d, "crun_a")
    out = _drain(d)[0]
    assert out["class"] == "product" and out["final_run_id"] == "crun_b"
    assert out["status"] == "failed"
    cycler = PreviewCycler(api, d, rows.append)
    cycler.note(out)
    assert cycler.completed == [], "a failed chain is never previewed"


def test_a_chain_that_loops_stops_instead_of_polling_forever():
    api = ChainApi({"crun_a": _blocked("crun_a", "crun_b"), "crun_b": _blocked("crun_b", "crun_a")})
    d = _driver(api, [])
    _track(d, "crun_a")
    out = _drain(d)[0]
    assert out["chain"] == ["crun_a", "crun_b"] and out["class"] == "product"


# -- the first merge on a fresh install (AR-54) -----------------------------------------------------

CARD = {"decision_id": "dec_first", "project_id": PROJECT, "run_id": "crun_first",
        "pull_request_url": "http://boss.local/local_soak-harness/lumen-market/pull/1",
        "pull_request_number": 1, "href": f"?project_id={PROJECT}&area=decisions&decision=dec_first",
        "label": "Approve the merge of change #1"}


def _refused(run_id: str, card: dict = CARD) -> dict:
    return {"id": run_id, "status": "failed", "phase": "done", "continued_in": None,
            "error": "The checkout of lumen-market (branch main) holds no application files …",
            "finalize_ctx": {"failure_class": "infra", "reason_code": "app_missing",
                             "waits_on_merge": {"branches": ["boss/code/crun_first"],
                                                "merge_card": card}}}


def test_a_refusal_that_names_its_merge_card_is_parked_and_the_owner_approves_it_once():
    assert merge_card_of(_refused("crun_2")) == CARD
    assert classify(_refused("crun_2")) == "parked", "waiting on a person's merge, not infra"
    api = ChainApi({"crun_2": _refused("crun_2"), "crun_3": _refused("crun_3")})
    rows: list[dict] = []
    d = _driver(api, rows)
    _track(d, "crun_2")
    _track(d, "crun_3")
    outs = _drain(d)
    assert [o["class"] for o in outs] == ["parked", "parked"]
    approvals = [p for p in api.posts if p[0] == "/v1/decisions/dec_first/approve"]
    assert len(approvals) == 1, "once per card, however many builds were refused on it"
    assert approvals[0][1]["actor"] == "usr_owner"
    card_rows = [r for r in rows if r.get("event") == "merge_card"]
    assert len(card_rows) == 1 and card_rows[0]["approved"] is True


def test_the_merge_card_is_approved_only_by_the_owner_session_and_only_in_the_soak_project():
    api = ChainApi({"crun_2": _refused("crun_2")})
    api.mode = "api-key"
    rows: list[dict] = []
    d = _driver(api, rows)
    _track(d, "crun_2")
    _drain(d)
    assert not [p for p in api.posts if "/approve" in p[0]]
    assert rows[0]["event"] == "merge_card" and rows[0]["approved"] is False
    assert "owner" in rows[0]["detail"]

    other = {**CARD, "decision_id": "dec_other", "project_id": "someone-elses"}
    api = ChainApi({"crun_4": _refused("crun_4", other)})
    rows = []
    d = _driver(api, rows)
    _track(d, "crun_4")
    _drain(d)
    assert not [p for p in api.posts if "/approve" in p[0]]
    assert rows[0]["approved"] is False and "someone-elses" in rows[0]["detail"]


def test_a_refusal_without_a_card_is_still_what_boss_classed_it():
    run = _refused("crun_5")
    run["finalize_ctx"].pop("waits_on_merge")
    assert merge_card_of(run) is None and classify(run) == "infra"
