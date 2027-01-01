"""case-ui's handshake with the API: GET /me answers who the bearer token is (roles, the
personal approval ceiling, tightest wins), and refuses without a token."""
from __future__ import annotations

from case_mgmt_support import make_core

from case_mgmt.api import PREFIX, create_app, token_digest


def _client(core, uids):
    from fastapi.testclient import TestClient

    app = create_app(core, token_digests={token_digest(f"tok-{u}"): u for u in uids})
    return TestClient(app), (lambda u: {"Authorization": f"Bearer tok-{u}"})


def test_me_names_the_token_holder_and_their_roles():
    core = make_core()
    client, as_ = _client(core, ["investigator-1", "admin-1"])
    assert client.get(f"{PREFIX}/me").status_code == 401
    body = client.get(f"{PREFIX}/me", headers=as_("investigator-1")).json()
    assert body == {"user_id": "investigator-1", "display_name": "Investigator 1",
                    "roles": ["checker", "investigator"], "kind": "user", "max_exposure": None}
    assert client.get(f"{PREFIX}/me", headers=as_("admin-1")).json()["roles"] == ["admin"]


def test_me_carries_the_tightest_personal_ceiling():
    core = make_core(overlay={"limits": {"users_max_exposure": {"checker-1": 250000,
                                                                "team-b": 50000}}})
    core.upsert_user("checker-1", display_name="Checker 1", roles=("checker",),
                     groups=("team-b",))
    client, as_ = _client(core, ["checker-1"])
    assert client.get(f"{PREFIX}/me", headers=as_("checker-1")).json()["max_exposure"] == 50000
