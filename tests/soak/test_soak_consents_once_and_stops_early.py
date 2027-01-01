"""The soak gives the owner's consent once per project, and stops early on a start that cannot work.

The first live short soak (2026-12-30) started no build: every POST /v1/code-tasks answered
`409 consent_required` (#642's one-click consent) and the harness tried 59 times. Now the local
owner consents for its own soak project as the console's consent card does, from the 409 body
alone, once; and N identical start failures in a row stop the soak with the reason.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from soak_harness import gate  # noqa: E402
from soak_harness.driver import Driver, consent_ask, consent_grant  # noqa: E402

PROJECT = "soak-harness"
ASK = {"error": "consent_required", "task": "Lumen Market store (soak-1)",
       "task_run_id": "pending:abc",
       "agents": [{"id": "agt_se", "name": "Software Engineer", "role_key": "software_engineer"},
                  {"id": "agt_pm", "name": "Product Manager", "role_key": "pm"}],
       "permissions": ["code.write", "repo.push"], "projects": [PROJECT], "github": None,
       "local": {"repo": "local_soak-harness/lumen-market", "repos": ["local_soak-harness/lumen-market"],
                 "summary": "on this machine", "names": ["Lumen market"]},
       "durations": [{"kind": "task", "label": "For this build only", "days": None},
                     {"kind": "standing", "label": "For 30 days", "days": 30}],
       "max_days": 90, "consent_id": "pcn_x", "consent_url": "/account/agents?consent=pcn_x"}


class ConsentApi:
    """An install whose builds need consent until the owner gives a standing grant."""

    principal = "usr_owner"
    auth_lost = False

    def __init__(self, mode: str = "owner-session", grant_status: int = 201):
        self.mode, self.grant_status = mode, grant_status
        self.grants: list[dict] = []
        self.starts = 0
        self.n = 0

    def post(self, path, body=None, **_):
        if path == "/v1/identity/me/delegations":
            assert "actor" not in body and "principal" not in body, "never names another identity"
            self.grants.append(body)
            return self.grant_status, ({"id": f"dlg_{len(self.grants)}"} if self.grant_status == 201
                                       else {"error": "forbidden"})
        if path == "/v1/code-tasks":
            self.starts += 1
            if not self.grants or self.grant_status != 201:
                return 409, dict(ASK)
            self.n += 1
            return 201, {"run_id": f"run-{self.n}"}
        return 200, {}

    def get(self, path, **_):
        return 200, {"id": path.rsplit("/", 1)[-1], "status": "completed", "phase": "done",
                     "finalize_ctx": {}}


def _driver(api, rows):
    d = Driver(api, rows.append, project=PROJECT, concurrency=2, poll=0)
    d.repo_owner, d.repo_name = "local_soak-harness", "lumen-market"
    d.start_backoff = 0.0
    return d


def test_the_grant_is_the_consent_cards_allow_for_n_days_from_the_409_alone():
    assert consent_ask(409, {"detail": ASK}) is ASK and consent_ask(409, ASK) is ASK
    assert consent_ask(422, ASK) is None and consent_ask(409, {"error": "nope"}) is None
    assert consent_grant(ASK) == {
        "agents": ["agt_se", "agt_pm"], "permissions": ["code.write", "repo.push"],
        "projects": [PROJECT], "kind": "standing", "days": 30,
        "purpose": "Lumen Market store (soak-1)",
        "local": {"repos": ["local_soak-harness/lumen-market"]}}


def test_the_owner_consents_once_per_project_and_every_build_starts():
    rows: list[dict] = []
    api = ConsentApi()
    d = _driver(api, rows)
    d.loop(deadline=time.monotonic() + 0.05)
    consents = [r for r in rows if r.get("event") == "consent"]
    assert len(api.grants) == 1 and len(consents) == 1, "once per project, never per build"
    assert consents[0]["project"] == PROJECT and consents[0]["grant_id"] == "dlg_1"
    assert consents[0]["principal"] == "usr_owner" and consents[0]["days"] == 30
    started = [r for r in rows if r["kind"] == "build_started"]
    assert len(started) >= 2 and not [r for r in rows if r.get("class") == "harness"]
    assert d.aborted is None
    judged = gate.judge(rows)
    assert judged["context"]["consent"][0]["grant_id"] == "dlg_1", "the report logs the consent"


def test_never_consents_without_the_owner_session():
    rows: list[dict] = []
    api = ConsentApi(mode="api-key")
    d = _driver(api, rows)
    d.loop(deadline=time.monotonic() + 3600)
    assert api.grants == [], "a key never fills a consent"
    assert d.aborted and "409:consent_required" in d.aborted


def test_identical_start_failures_stop_the_soak_with_the_reason():
    rows: list[dict] = []
    api = ConsentApi(grant_status=403)
    d = _driver(api, rows)
    t0 = time.monotonic()
    d.loop(deadline=time.monotonic() + 3600)            # would run an hour; stops at once
    assert time.monotonic() - t0 < 5
    assert api.starts == d.abort_after and len(api.grants) == 1, \
        "one consent attempt, then N identical refusals and a stop"
    aborted = [r for r in rows if r.get("event") == "aborted"]
    assert len(aborted) == 1 and "consent_required" in aborted[0]["detail"]
    crit = {c["criterion"]: c for c in gate.judge(rows)["criteria"]}
    assert crit["the harness kept starting builds"]["status"] == gate.FAIL
    assert "could not start" in crit["the harness kept starting builds"]["detail"]
