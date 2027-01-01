"""The "New sign-in from a new device … Not you?" notice is news, not noise (first-run walk
2027-01-01: every fresh browser profile on one laptop showed the last profile's sign-in, at the
top of every recorded screen). A sign-in from THIS session's own address and browser is the
person's own, so it is not shown; one from another address or browser still is.
"""
from __future__ import annotations

from sqlalchemy import text

from apps.api.tests.identity_s1_world import (  # noqa: F401  (world is a fixture)
    fresh_client,
    make_user,
    sign_in,
    world,
)


def _session_of(engine, pid):
    with engine.connect() as db:
        return db.execute(text("SELECT id, host(ip), user_agent FROM identity_sessions WHERE "
                               "principal_id = :p ORDER BY created_at DESC LIMIT 1"),
                          {"p": pid}).first()


def _new_device(engine, pid, ip, user_agent) -> int:
    with engine.begin() as db:
        org = db.execute(text("SELECT org_id FROM identity_principals WHERE id = :p"), {"p": pid}).scalar()
        seq = int(db.execute(text("SELECT coalesce(max(seq), 0) + 1 FROM identity_security_events "
                                  "WHERE org_id = :o"), {"o": org}).scalar())
        db.execute(text("INSERT INTO identity_security_events (org_id, seq, ts, stream, event_type, "
                        "outcome, actor_principal_id, session_ref, ip, user_agent, prev_hash, hash) "
                        "VALUES (:o, :s, now(), 'security', 'auth.new_device', 'info', :p, "
                        "'ses_another_profile', CAST(:ip AS inet), :ua, :h, :h)"),
                   {"o": org, "s": seq, "p": pid, "ip": ip, "ua": user_agent, "h": b"\0" * 32})
    return seq


def _notices(client):
    me = client.get("/v1/identity/me")
    assert me.status_code == 200, me.text
    return [b["id"] for b in me.json()["banners"] if b["kind"] == "new_device"]


def test_a_sign_in_from_this_machine_and_browser_is_not_news(world, engine):
    world.smtp = False
    pid = make_user(engine, "notice-once@example.test")
    browser = fresh_client()
    assert sign_in(browser, "notice-once@example.test").status_code == 200
    _sid, ip, user_agent = _session_of(engine, pid)
    assert user_agent, "the session keeps its browser"

    # Another fresh profile of the same browser on the same machine signed in: not news here.
    _new_device(engine, pid, ip, user_agent)
    assert _notices(browser) == []

    # A sign-in from somewhere else is still told.
    elsewhere = _new_device(engine, pid, "203.0.113.77", user_agent)
    assert _notices(browser) == [f"new_device.{elsewhere}"]
    other_browser = _new_device(engine, pid, ip, "SomeOtherBrowser/9.0")
    assert _notices(browser) == [f"new_device.{other_browser}"]
