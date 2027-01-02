"""The identity check asks once more when the database had dropped its connection (2027-01-02).

After the host slept, `GET /v1/self-fixes/tickets` was refused 503 "not_evaluated
self_fix:ticket_read (object rules error: InternalError)": Postgres had ended the pooled session
(idle-in-transaction timeout, SQLSTATE 25P03) and the guard failed closed on it, though nothing
about the request was wrong. SQLAlchemy marks such an error `connection_invalidated` and the pool
replaces the connection, so the guard asks once more; any other error still fails closed, and the
log now carries the SQLSTATE.
"""
from __future__ import annotations

import pytest

from boss_engine.identity import enforcement
from boss_engine.identity.authz import Decision
from boss_engine.identity.declarations import Permit
from boss_engine.identity.enforcement import evaluate, evaluate_object_rules, once_more_if_dropped
from boss_engine.identity.principal import AuthContext, AuthMethod, Principal, PrincipalKind, PrincipalStatus
from boss_engine.identity.scope import RequestValues, ResolvedScope, Scope


class _Orig(Exception):
    sqlstate = "25P03"


class Dropped(Exception):
    """What SQLAlchemy raises on a connection the server ended."""
    connection_invalidated = True
    orig = _Orig()


class Broken(Exception):
    connection_invalidated = False
    orig = type("O", (Exception,), {"sqlstate": "42P01"})()


def _ctx() -> AuthContext:
    return AuthContext(Principal("usr_owner", PrincipalKind.USER, "org_1", PrincipalStatus.ACTIVE,
                                 "Owner"), AuthMethod.SESSION)


def _flaky(times: int, exc: type[Exception], value):
    calls = {"n": 0}

    def fn(*_a, **_k):
        calls["n"] += 1
        if calls["n"] <= times:
            raise exc("boom")
        return value
    return fn, calls


def test_once_more_if_dropped():
    fn, calls = _flaky(1, Dropped, "ok")
    assert once_more_if_dropped(fn) == "ok" and calls["n"] == 2
    fn, calls = _flaky(1, Broken, "ok")
    with pytest.raises(Broken):
        once_more_if_dropped(fn)
    assert calls["n"] == 1, "a real error is never retried"


def test_the_check_survives_one_dropped_connection():
    access = Permit("project:read", Scope.org())
    scope = ResolvedScope.org_level("org_1")
    resolve, resolved = _flaky(1, Dropped, scope)
    check, checked = _flaky(1, Dropped, Decision.allow("project:read", scope))
    outcome = evaluate(access, authenticate=_ctx, values=lambda: RequestValues({}, {}),
                       org_id=lambda c: c.principal.org_id, check=check,
                       resolve=lambda spec, values, org: resolve())
    assert outcome.allowed, outcome
    assert resolved["n"] == 2 and checked["n"] == 2


def test_a_real_error_still_fails_closed_and_says_its_sqlstate():
    access = Permit("project:read", Scope.org())
    scope = ResolvedScope.org_level("org_1")
    check, _ = _flaky(5, Broken, None)
    outcome = evaluate(access, authenticate=_ctx, values=lambda: RequestValues({}, {}),
                       org_id=lambda c: c.principal.org_id, check=check,
                       resolve=lambda spec, values, org: scope)
    assert not outcome.allowed and "42P01" in outcome.detail


def test_object_rules_survive_one_dropped_connection(monkeypatch):
    access = Permit("project:read", Scope.org())
    scope = ResolvedScope.org_level("org_1")
    calls = {"n": 0}

    def once(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Dropped("terminating connection due to idle-in-transaction timeout")
        return None
    monkeypatch.setattr(enforcement, "_object_rules_once", once)
    assert evaluate_object_rules(access, _ctx(), scope, RequestValues({}, {}),
                                 check=lambda *a: None, named_skip=()) is None
    assert calls["n"] == 2
    def always(*_a, **_k):
        raise Dropped("terminating connection")
    monkeypatch.setattr(enforcement, "_object_rules_once", always)   # every attempt drops:
    refused = evaluate_object_rules(access, _ctx(), scope, RequestValues({}, {}),
                                    check=lambda *a: None, named_skip=())
    # fail closed, with the SQLSTATE in the log line
    assert refused is not None and not refused.allowed and "25P03" in refused.detail
