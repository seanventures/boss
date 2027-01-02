"""A run-scoped request without `project_id` is checked where the run lives (operator, 2027-01-02).

The run page (`?area=delivery_workflows&wfr=wfr_…&page=full`) never left "Loading": a console read
of `GET /v1/workflow-runs/{run_id}` went out without `?project_id=` and the guard answered 422
`scope_unresolved` — though the run names its own project. The class, for EVERY route whose
declaration is `Scope.project(query=|body=)` and whose path names an object by id:

  * no `project_id`: the scope is the object's project (scope.from_path_object), the permission is
    checked THERE (a person of project A cannot reach B's run by leaving the project out), and the
    handler is handed that project, in the query or the body it validates from;
  * a `project_id` that disagrees with the object's is refused 404 (the central confinement), never
    trusted.

Object loaders are pointed by id prefix, as in test_identity_authz_confinement.py: b_* lives in
project B, x_* in another org, everything else in project A.
"""
from __future__ import annotations

import re

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from apps.api.app import identity_guard
from apps.api.app.main import app
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.identity import object_rules
from boss_engine.identity import scope as scope_module
from boss_engine.identity.declarations import ACCESS_ATTR, Permit, access_of
from boss_engine.identity.object_kinds import kinds_for_id
from boss_engine.identity.scope import RequestValues, ScopeNotFound, ScopeSource


def _path_ids(path: str) -> list[str]:
    return [name for name in re.findall(r"{(\w+)(?::\w+)?}", path) if kinds_for_id(name)]


def _derivable_ops():
    """Every (method, path) whose project is asked for in the query or body and whose path names
    an object by an id the guard can look up."""
    for route in app.router.routes:
        if not isinstance(route, APIRoute):
            continue
        access = access_of(route.endpoint)
        if not (isinstance(access, Permit) and access.scope.source == ScopeSource.PROJECT
                and not access.scope.org_when_absent):
            continue
        where, _name = access.scope.location or ("", "")
        if where not in ("query", "body") or "project_id" in re.findall(r"{(\w+)", route.path):
            continue
        if not _path_ids(route.path):
            continue
        for method in sorted(route.methods or ()):
            yield method, route.path, access


OPS = list(_derivable_ops())


def _echo_app() -> FastAPI:
    """Every route of the API, same declaration, behind the same guard; the handler answers the
    project it was handed (query or body), so the test sees what a real handler would read."""
    mirror = FastAPI(dependencies=[Depends(identity_guard.enforce_access)], openapi_url=None,
                     docs_url=None, redoc_url=None)
    identity_guard.install(mirror)
    for route in app.router.routes:
        if isinstance(route, APIRoute):
            async def echo(request: Request) -> dict:
                body = None
                if request.method in ("POST", "PUT", "PATCH", "DELETE"):
                    try:
                        body = await request.json()
                    except Exception:  # noqa: BLE001
                        body = None
                return {"query": request.query_params.get("project_id"),
                        "body": body.get("project_id") if isinstance(body, dict) else None}

            echo.__module__ = route.endpoint.__module__
            setattr(echo, ACCESS_ATTR, access_of(route.endpoint))
            mirror.add_api_route(route.path, echo, methods=sorted(route.methods or ()))
    return mirror


@pytest.fixture(scope="module")
def mirror():
    return TestClient(_echo_app())


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    return IdentityWorld.create(engine)


@pytest.fixture(scope="module")
def admin(world):
    person = world.person("admin-of-a-derived")
    world.bind(person, "admin", project=world.project_a)
    return person


@pytest.fixture
def placed(monkeypatch, world):
    def loader(shared):
        def load(db, oid):
            oid = str(oid)
            if oid.startswith("x_"):
                return ("org_somebody_else", "p_somebody_else")
            if oid.startswith("b_"):
                return None if shared else (world.org, world.project_b)
            return (world.org, world.project_a)
        return load
    for kind in scope_module.registered_object_kinds():
        monkeypatch.setitem(scope_module._OBJECT_LOADERS, kind,  # noqa: SLF001
                            loader(kind in object_rules.ORG_SHARED_KINDS))


def _request(method: str, path: str, access: Permit, object_id: str, project_id: str | None):
    url = path
    for name in re.findall(r"{(\w+)(?::\w+)?}", path):
        url = re.sub(r"{" + name + r"(?::\w+)?}", object_id if kinds_for_id(name) else "k", url)
    where, name = access.scope.location or ("", "")
    params = {name: project_id} if (where == "query" and project_id) else {}
    req = {"method": method, "url": url, "params": params,
           "headers": {"sec-fetch-site": "same-origin"}}
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        req["json"] = {name: project_id} if (where == "body" and project_id) else {}
    return req


def test_the_reported_run_route_is_in_the_class():
    assert ("GET", "/v1/workflow-runs/{run_id}") in {(m, p) for m, p, _a in OPS}
    assert ("POST", "/v1/workflow-runs/{run_id}/chain/load") in {(m, p) for m, p, _a in OPS}


@pytest.mark.parametrize("method,path,access", OPS, ids=[f"{m} {p}" for m, p, _a in OPS])
def test_a_request_without_project_id_is_checked_at_the_objects_project(
        method, path, access, mirror, world, admin, placed):
    where, name = access.scope.location or ("", "")
    with world.acting_as(world.ctx(admin)):
        mine = mirror.request(**_request(method, path, access, "a_obj", None))
        theirs = mirror.request(**_request(method, path, access, "b_obj", None))
        mismatched = mirror.request(**_request(method, path, access, "b_obj", world.project_a))
        elsewhere = mirror.request(**_request(method, path, access, "x_obj", None))
    # A's own object: allowed, and the handler reads A.
    assert mine.status_code != 422, mine.text
    if mine.status_code == 200:
        assert mine.json()[where] == world.project_a, (mine.json(), where, name)
    # B's object: checked at B, where the caller holds nothing.
    assert theirs.status_code in (403, 404), theirs.text
    # A project_id that disagrees with the object's: not found, never trusted.
    assert mismatched.status_code == 404, mismatched.text
    # Another org's object: not found.
    assert elsewhere.status_code in (404, 422), elsewhere.text


def test_a_mismatched_project_id_on_the_run_is_not_found(mirror, world, admin, placed):
    with world.acting_as(world.ctx(admin)):
        ok = mirror.get("/v1/workflow-runs/wfr_a1", params={"project_id": world.project_a})
        derived = mirror.get("/v1/workflow-runs/wfr_a1")
        wrong = mirror.get("/v1/workflow-runs/b_wfr", params={"project_id": world.project_a})
        lying = mirror.get("/v1/workflow-runs/wfr_a1", params={"project_id": world.project_b})
    assert ok.status_code == 200 and ok.json()["query"] == world.project_a, ok.text
    assert derived.status_code == 200 and derived.json()["query"] == world.project_a, derived.text
    assert wrong.status_code == 404, wrong.text
    # Named B, holds nothing in B: refused at B (the run's own project is never swapped in).
    assert lying.status_code in (403, 404), lying.text


def test_from_path_object_rules(world, placed):
    values = RequestValues(path_params={"run_id": "wfr_1"}, query={})
    got = scope_module.from_path_object(values, org_id=world.org)
    assert got is not None and got.project_id == world.project_a and got.derived_from
    # An id that names nothing, or a name that is no object: nothing to derive from.
    assert scope_module.from_path_object(RequestValues(path_params={"role_key": "x"}, query={}),
                                         org_id=world.org) is None
    # Path objects in two projects: the request must say which.
    two = RequestValues(path_params={"run_id": "a_r", "task_id": "b_t"}, query={})
    assert scope_module.from_path_object(two, org_id=world.org) is None
    # Only in another org: not found.
    with pytest.raises(ScopeNotFound):
        scope_module.from_path_object(RequestValues(path_params={"run_id": "x_r"}, query={}),
                                      org_id=world.org)
