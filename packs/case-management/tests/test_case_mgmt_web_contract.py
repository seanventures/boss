"""The web app's contract with the API (case-ui): the real answers of GET /me, /config,
/cases/{id}, /alerts/{id} and /cases/{id}/notes for a case waiting on its second approval tier,
kept as the fixture the web app's typed-client tests read
(app/web/tests/fixtures/case-core-contract.json). A change to any of these shapes fails here
first; regenerate with CASE_UI_REGEN=1 and let the web tests say what it breaks."""
from __future__ import annotations

import json
import os
from pathlib import Path

from case_mgmt_support import add_customer, ingest_one, make_core

from case_mgmt.api import PREFIX, create_app, token_digest

FIXTURE = (Path(__file__).resolve().parents[1] / "app" / "web" / "tests" / "fixtures"
           / "case-core-contract.json")
USERS = ("investigator-1", "checker-1", "mlro-1", "analyst-2")


def _answers() -> dict:
    from fastapi.testclient import TestClient

    core = make_core()
    add_customer(core, "CUST-A", kyc="high", name="Customer A")
    a = ingest_one(core, ref="J1", amount="48000", raw=75)
    inv = core.actor("investigator-1")
    core.transition_alert(a.alert_id, "claim", inv)
    case_id = core.transition_alert(a.alert_id, "promote", inv).case_id
    core.transition_case(case_id, "start", inv)
    core.add_note(inv, "Asked the relationship team for source of funds.", case_id=case_id)
    core.transition_case(case_id, "propose", inv, {"outcome": "sar_filed", "reason_code": "TP-SAR"})
    core.transition_case(case_id, "approve", core.actor("checker-1"))
    client = TestClient(create_app(core, token_digests={token_digest(f"tok-{u}"): u for u in USERS}))

    def get(path: str, user: str):
        r = client.get(PREFIX + path, headers={"Authorization": f"Bearer tok-{user}"})
        assert r.status_code == 200, (path, r.status_code, r.text)
        return r.json()

    notes = get(f"/cases/{case_id}/notes", "mlro-1")
    for n in notes["notes"]:  # a random id: the shape is the contract, not the value
        n["note_id"] = "note-<id>"
    return {
        "case_id": case_id,
        "alert_id": a.alert_id,
        "me": {u: get("/me", u) for u in USERS},
        "config": get("/config", "mlro-1"),
        "case": {u: get(f"/cases/{case_id}", u) for u in USERS},
        "alert": get(f"/alerts/{a.alert_id}", "mlro-1"),
        "notes": notes,
    }


def test_the_web_fixture_is_what_the_api_answers():
    got = json.loads(json.dumps(_answers(), sort_keys=True, default=str))
    if os.environ.get("CASE_UI_REGEN"):
        FIXTURE.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    want = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert got == want, "the API's shapes changed: CASE_UI_REGEN=1, then run the web tests"
