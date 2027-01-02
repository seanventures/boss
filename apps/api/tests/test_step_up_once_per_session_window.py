"""STEP-UP ONCE PER SESSION WINDOW (first-run issues 6 and 23, 2027-01-01).

A solo owner recording a build was asked "Confirm it's you" (a 6-digit code) at the merge and again
at a feature's agent consent: every step-up permission shared one 10-minute window. And pressing
Cancel on that sheet signed the browser out: a step-up made by another client of the same session
had rotated the token, revoking the one the browser held.

Pinned here:
  * the routine step-up permissions (merge, approve, let your own agents act for you, edit a
    project/workflow/agent) honour a second factor for the org's `step_up_routine_minutes`
    (default 12 h); every critical and identity-administration permission keeps `step_up_minutes`;
  * the windows are read from the org's policy in Postgres and the session row's mfa_at: any API
    instance decides the same (two connections);
  * a step-up leaves the token it replaced working UNELEVATED while the new one lives, so another
    tab or client is never signed out by it, and a copy of the old token never gains the factor;
    signing out, revoking or "sign out everywhere" ends both;
  * /me/permissions reports the routine window, so the console hint agrees with the API.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from apps.api.tests.identity_fxd_support import session_ctx
from boss_engine.identity import authz, sessions
from boss_engine.identity.permissions_gen import PERMISSION_META
from boss_engine.identity.policy import IdentityPolicy
from boss_engine.identity.scope import ResolvedScope


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    return IdentityWorld.create(engine)


@pytest.fixture(scope="module")
def owner(world):
    person = world.person("solo-owner")
    world.bind(person, "owner")
    return person


def _decide(world, owner, permission: str, age: timedelta):
    scope = (ResolvedScope.org_level(world.org) if PERMISSION_META[permission].scope == "org"
             else ResolvedScope.in_project(world.org, world.project_a))
    with world.engine.begin() as db:
        return authz.check(session_ctx(owner, mfa_age=age), permission, scope, db=db, question=True)


def test_ordinary_work_is_routine_and_sensitive_actions_are_not():
    routine = authz.ROUTINE_STEP_UP
    for key in ("github:merge", "decision:approve", "delegation:grant", "project:update",
                "workflow:publish", "agent:update"):
        assert key in routine, key
    for key in ("secret:manage", "host:manage", "deployment:production", "approval_rule:manage",
                "model_provider:manage", "user:invite", "role_binding:assign", "owner:assign",
                "api_key:manage_own", "security_policy:manage"):
        assert key not in routine, key
    assert all(PERMISSION_META[k].step_up and not PERMISSION_META[k].critical for k in routine)
    # Only delegation:grant is routine from the identity administration.
    assert {k for k in routine if PERMISSION_META[k].category == "Identity and access"} == {"delegation:grant"}
    assert IdentityPolicy().step_up_routine_minutes == 12 * 60


@pytest.mark.parametrize("permission", ["github:merge", "decision:approve", "delegation:grant"])
def test_a_second_factor_an_hour_old_still_covers_routine_work(world, owner, permission):
    assert _decide(world, owner, permission, timedelta(hours=1)).allowed
    late = _decide(world, owner, permission, timedelta(minutes=12 * 60 + 1))
    assert not late.allowed and late.reason == authz.DenyReason.STEP_UP_REQUIRED


@pytest.mark.parametrize("permission", ["secret:manage", "host:manage", "user:invite"])
def test_a_sensitive_action_still_asks_after_ten_minutes(world, owner, permission):
    assert _decide(world, owner, permission, timedelta(minutes=9)).allowed
    stale = _decide(world, owner, permission, timedelta(minutes=11))
    assert not stale.allowed and stale.reason == authz.DenyReason.STEP_UP_REQUIRED


def test_the_routine_window_is_the_orgs_policy_and_never_shorter_than_step_up_minutes(world, owner):
    def put(policy: str) -> None:
        with world.engine.begin() as db:
            db.execute(text("INSERT INTO identity_settings (org_id, policy, epoch) VALUES (:o, CAST(:p AS jsonb), 1) "
                            "ON CONFLICT (org_id) DO UPDATE SET policy = identity_settings.policy || CAST(:p AS jsonb)"),
                       {"o": world.org, "p": policy})
            authz.bump_epoch(world.org, db=db, reason="test.step_up_routine_minutes")

    try:
        put('{"step_up_routine_minutes": 30}')
        assert _decide(world, owner, "github:merge", timedelta(minutes=29)).allowed
        assert not _decide(world, owner, "github:merge", timedelta(minutes=31)).allowed
        put('{"step_up_routine_minutes": 1}')       # below step_up_minutes: the short window holds
        assert _decide(world, owner, "github:merge", timedelta(minutes=9)).allowed
    finally:
        with world.engine.begin() as db:
            db.execute(text("UPDATE identity_settings SET policy = policy - 'step_up_routine_minutes' "
                            "WHERE org_id = :o"), {"o": world.org})
            authz.bump_epoch(world.org, db=db, reason="test.step_up_routine_minutes")


def _issue(db, world, owner, *, mfa_at, replaces=None, stepped_up=False):
    return sessions.issue(db, principal_id=owner.id, org_id=world.org, methods=["pwd", "totp"],
                          mfa_at=mfa_at, ip="192.0.2.10", user_agent="test", device_id_hash=None,
                          replaces=replaces, stepped_up=stepped_up)


def test_a_step_up_elsewhere_never_signs_the_other_token_out(world, owner):
    """One instance writes the step-up; another reads both tokens (two connections)."""
    old_mfa = datetime.now(timezone.utc) - timedelta(hours=2)
    with world.engine.begin() as db:
        first = _issue(db, world, owner, mfa_at=old_mfa)
        second = _issue(db, world, owner, mfa_at=datetime.now(timezone.utc),
                        replaces=first.session_id, stepped_up=True)
    with world.engine.connect() as other:
        kept = sessions.lookup(other, first.token)
        fresh = sessions.lookup(other, second.token)
        joined = sessions.lookup_with_principal(other, first.token)
    assert kept is not None and joined is not None and fresh is not None
    # The old token is UNELEVATED: its own second factor, not the step-up's.
    assert kept.id == first.session_id and abs((kept.mfa_at - old_mfa).total_seconds()) < 1
    assert (datetime.now(timezone.utc) - fresh.mfa_at) < timedelta(minutes=1)
    # Signing out the stepped-up session ends the old token too.
    with world.engine.begin() as db:
        assert sessions.revoke(db, second.session_id, by=owner.id, reason="logout")
    with world.engine.connect() as other:
        assert sessions.lookup(other, first.token) is None


def test_signing_out_from_the_old_token_ends_the_sitting(world, owner):
    with world.engine.begin() as db:
        first = _issue(db, world, owner, mfa_at=datetime.now(timezone.utc))
        second = _issue(db, world, owner, mfa_at=datetime.now(timezone.utc),
                        replaces=first.session_id, stepped_up=True)
        assert sessions.revoke(db, first.session_id, by=owner.id, reason="logout")
    with world.engine.connect() as other:
        assert sessions.lookup(other, first.token) is None
        assert sessions.lookup(other, second.token) is None


def test_sign_out_everywhere_and_other_rotations_still_end_the_old_token(world, owner):
    with world.engine.begin() as db:
        a = _issue(db, world, owner, mfa_at=datetime.now(timezone.utc))
        b = _issue(db, world, owner, mfa_at=datetime.now(timezone.utc), replaces=a.session_id, stepped_up=True)
        c = _issue(db, world, owner, mfa_at=datetime.now(timezone.utc))
        d = _issue(db, world, owner, mfa_at=datetime.now(timezone.utc), replaces=c.session_id)  # a sign-in rotation
    with world.engine.connect() as other:
        assert sessions.lookup(other, c.token) is None and sessions.lookup(other, d.token) is not None
        assert sessions.lookup(other, a.token) is not None
    with world.engine.begin() as db:
        sessions.revoke_all(db, owner.id, by=owner.id, reason="sign out everywhere")
    with world.engine.connect() as other:
        assert all(sessions.lookup(other, s.token) is None for s in (a, b, c, d))


def test_me_permissions_reports_the_routine_window(world, owner):
    client = TestClient(app, raise_server_exceptions=False)
    with world.acting_as(session_ctx(owner, mfa_age=timedelta(minutes=30))):
        got = client.get(f"/v1/identity/me/permissions?project_id={world.project_a}")
    assert got.status_code == 200, got.text[:300]
    body = got.json()
    assert body["step_up_fresh_until"] is None             # the short window has passed
    until = datetime.fromisoformat(body["routine_step_up_fresh_until"].replace("Z", "+00:00"))
    assert until > datetime.now(timezone.utc) + timedelta(hours=11)
