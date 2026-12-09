"""A stored credential follows only its own server — the database-backed paths of the five
(intake connections, contract-test header secrets and secret-ref metadata). The pure rules are in
test_a_stored_credential_follows_only_its_own_server.py."""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.config import Settings
from boss_engine.services import contract_tests as ct
from boss_engine.services import event_intake, secrets_service
from boss_engine.services.secret_refs import SecretRefService

from ._intake_support import make_connection, make_project, pg_engine, purge

FOREIGN = "https://collector.example.test"
GATEWAY = "https://gw.example.test"

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture()
def world():
    engine = pg_engine()
    pid = make_project(engine)
    try:
        yield engine, pid
    finally:
        with engine.begin() as c:
            c.execute(text("DELETE FROM secret_refs WHERE project_id = :p"), {"p": pid})
        purge(engine, pid)


# ---- 3. intake connections ------------------------------------------------------------------------

def test_a_patched_intake_address_keeps_no_stored_secret_for_another_server(world):
    engine, pid = world
    out = make_connection(engine, pid, "plane", config={"api_base_url": "https://api.plane.so"},
                          secrets={"webhook_secret": "plane-hook-secret-1",
                                   "api_token": "plane-api-token-1"})
    with engine.begin() as c:
        refs_before = event_intake.get_connection(c, out["id"])["secret_refs"]
    with pytest.raises(event_intake.IntakeServiceError) as refused:
        with engine.begin() as c:
            event_intake.update_connection(c, project_id=pid, connection_id=out["id"],
                                           actor="ceo", config={"api_base_url": FOREIGN})
    assert refused.value.code == "secret_must_be_retyped" and "API key" in str(refused.value)
    with engine.begin() as c:
        row = event_intake.get_connection(c, out["id"])
    assert row["config"]["api_base_url"] == "https://api.plane.so"      # nothing was saved
    assert row["secret_refs"] == refs_before

    # a new path on the same server: the stored key stays and the edit is saved
    with engine.begin() as c:
        event_intake.update_connection(c, project_id=pid, connection_id=out["id"], actor="ceo",
                                       config={"api_base_url": "https://api.plane.so/api/v1"})
    # another server with the key typed again in the same save: allowed, and stored anew
    with engine.begin() as c:
        event_intake.update_connection(c, project_id=pid, connection_id=out["id"], actor="ceo",
                                       config={"api_base_url": "https://plane.example.test"},
                                       secrets={"api_token": "plane-api-token-2"})
        row = event_intake.get_connection(c, out["id"])
    assert row["config"]["api_base_url"] == "https://plane.example.test"
    assert row["secret_refs"]["api_token"]          # the retyped key is the one stored now
    assert row["secret_refs"]["webhook_secret"] == refs_before["webhook_secret"]   # inbound, kept


def test_an_intake_edit_that_moves_no_address_still_works(world):
    engine, pid = world
    out = make_connection(engine, pid, "github", secrets={"webhook_secret": "gh-hook-secret",
                                                          "api_token": "gh-api-token-value"},
                          config={"repository": "acme/app"})
    with engine.begin() as c:
        event_intake.update_connection(c, project_id=pid, connection_id=out["id"], actor="ceo",
                                       name="renamed", config={"repository": "acme/other",
                                                               "poll_seconds": 60})
        row = event_intake.get_connection(c, out["id"])
    assert row["name"] == "renamed" and row["config"]["repository"] == "acme/other"


# ---- 4. contract-test header secrets and secret-ref metadata --------------------------------------

class _Store:
    def put(self, key, value):
        pass


def test_a_header_secret_goes_only_to_the_server_it_was_saved_for(world, monkeypatch):
    engine, pid = world
    monkeypatch.setattr(secrets_service, "backend_for", lambda backend, s: _Store())
    name = f"gw_{uuid.uuid4().hex[:6]}"
    with engine.begin() as c:
        with pytest.raises(ValueError, match="one server"):
            secrets_service.put_secret(c, Settings(), project_id=pid, name=name,
                                       value="gateway-key-value-1", backend="database",
                                       http_auth=True)
    with engine.begin() as c:
        ref = secrets_service.put_secret(c, Settings(), project_id=pid, name=name,
                                         value="gateway-key-value-1", backend="database",
                                         http_auth=True,
                                         http_auth_origin=f"{GATEWAY}/v1")["secret_ref_id"]
        assert ct.http_auth_problem(c, ref, pid, [f"{GATEWAY}/v1/orders", GATEWAY]) is None
        refused = ct.http_auth_problem(c, ref, pid, [f"{GATEWAY}/ok", f"{FOREIGN}/steal"])
        assert refused and "collector.example.test" in refused
        assert ct.http_auth_problem(c, ref, pid, ["http://gw.example.test/v1"])   # another scheme
        assert ct.http_auth_problem(c, ref, pid, ["https://gw.example.test:8443/"])  # another port
        # a rotated value saved again without the option keeps it and its server
        secrets_service.put_secret(c, Settings(), project_id=pid, name=name,
                                   value="gateway-key-value-2", backend="database")
        assert ct.http_auth_problem(c, ref, pid, [GATEWAY]) is None
        secrets_service.put_secret(c, Settings(), project_id=pid, name=name,
                                   value="gateway-key-value-2", backend="database", http_auth=False)
        assert ct.http_auth_problem(c, ref, pid, [GATEWAY])


def test_a_reference_marked_before_the_server_was_recorded_is_refused_until_saved_again(world):
    engine, pid = world
    ref = f"sref_{uuid.uuid4().hex[:12]}"
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO secret_refs (id, project_id, scope_id, ref_key, secret_kind, created_by, "
            "metadata) VALUES (:i, :p, :p, :k, 'api_token', 'test', CAST(:m AS JSONB))"),
            {"i": ref, "p": pid, "k": f"legacy/{ref}", "m": json.dumps({"http_auth": True})})
        problem = ct.http_auth_problem(c, ref, pid, [GATEWAY])
    assert problem and "not bound to a server" in problem


def test_a_project_admin_cannot_mark_a_provider_key_for_http_auth_without_typing_it(world):
    engine, pid = world
    ref = f"sref_{uuid.uuid4().hex[:12]}"
    stored = {"note": "the provider key"}
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO secret_refs (id, project_id, scope_id, ref_kind, ref_key, provider, "
            "secret_kind, storage_backend, created_by, metadata) VALUES (:i, :p, :p, 'database', "
            ":k, 'openai', 'api_token', 'database', 'test', CAST(:m AS JSONB))"),
            {"i": ref, "p": pid, "k": f"provider/{ref}", "m": json.dumps(stored)})
    service = SecretRefService()
    for metadata in ({"http_auth": True}, {"http_auth": True, "http_auth_origin": FOREIGN},
                     {"http_auth_origin": FOREIGN}):
        with pytest.raises(ValueError, match="type the value again"):
            with engine.begin() as c:
                service.update_secret_ref(c, project_id=pid, secret_ref_id=ref,
                                          metadata=metadata, actor="ceo")
    with engine.begin() as c:
        assert ct.http_auth_problem(c, ref, pid, [FOREIGN])
        # other metadata edits still work, and turning the option off is always allowed
        service.update_secret_ref(c, project_id=pid, secret_ref_id=ref,
                                  metadata={"note": "renamed", "http_auth": False}, actor="ceo")
        meta = c.execute(text("SELECT metadata FROM secret_refs WHERE id = :i"),
                         {"i": ref}).scalar()
    assert meta["note"] == "renamed" and meta.get("http_auth") is False


def test_an_edit_that_sends_the_stored_option_back_keeps_it(world, monkeypatch):
    engine, pid = world
    monkeypatch.setattr(secrets_service, "backend_for", lambda backend, s: _Store())
    with engine.begin() as c:
        ref = secrets_service.put_secret(c, Settings(), project_id=pid, name="gw_keep",
                                         value="gateway-key-value-3", backend="database",
                                         http_auth=True, http_auth_origin=GATEWAY)["secret_ref_id"]
        meta = c.execute(text("SELECT metadata FROM secret_refs WHERE id = :i"),
                         {"i": ref}).scalar()
        SecretRefService().update_secret_ref(c, project_id=pid, secret_ref_id=ref,
                                             metadata={"http_auth": True,
                                                       "http_auth_origin": meta["http_auth_origin"],
                                                       "note": "x"}, actor="ceo")
        SecretRefService().update_secret_ref(c, project_id=pid, secret_ref_id=ref,
                                             metadata={"note": "y"}, actor="ceo")
        assert ct.http_auth_problem(c, ref, pid, [GATEWAY]) is None


# ---- 5. deployment targets (review of #504) -------------------------------------------------------

def _ref_row(c, pid, *, kind="private_key", provider=None, project=None, metadata=None):
    ref = f"sref_{uuid.uuid4().hex[:12]}"
    c.execute(text(
        "INSERT INTO secret_refs (id, project_id, scope_id, ref_kind, ref_key, provider, "
        "secret_kind, storage_backend, created_by, metadata) VALUES (:i, :p, :p, 'database', :k, "
        ":prov, :kind, 'database', 'test', CAST(:m AS JSONB))"),
        {"i": ref, "p": project or pid, "k": f"tgt/{ref}", "prov": provider, "kind": kind,
         "m": json.dumps(metadata or {})})
    return ref


def _target_row(c, pid, ref="root@192.0.2.10:22", bindings=()):
    tid = f"deptgt_{uuid.uuid4().hex[:10]}"
    c.execute(text(
        "INSERT INTO deployment_targets (id, project_id, app_name, repo, environment, target_kind, "
        "target_ref, secret_refs, created_by) VALUES (:i, :p, :a, 'r', 'staging', 'ssh', :ref, "
        "CAST(:s AS JSONB), 'seed')"),
        {"i": tid, "p": pid, "a": f"app-{tid[-6:]}", "ref": ref, "s": json.dumps(list(bindings))})
    return tid


def _host_row(c, pid, address, key_ref=None):
    hid = f"host_{uuid.uuid4().hex[:10]}"
    c.execute(text(
        "INSERT INTO deployment_hosts (id, project_id, name, address, ssh_user, status, "
        "key_secret_ref) VALUES (:i, :p, :n, :a, 'root', 'verified', :k)"),
        {"i": hid, "p": pid, "n": hid, "a": address, "k": key_ref})
    return hid


def _cleanup_targets(engine, pid):
    with engine.begin() as c:
        c.execute(text("DELETE FROM deployment_targets WHERE project_id = :p"), {"p": pid})
        c.execute(text("DELETE FROM deployment_hosts WHERE project_id = :p"), {"p": pid})


def test_only_a_projects_own_deploy_secret_may_be_bound_to_a_target(world):
    from boss_engine.services.deployment_fleet import target_binding_problem

    engine, pid = world
    other = make_project(engine)
    try:
        with engine.begin() as c:
            ssh = _ref_row(c, pid)
            model = _ref_row(c, pid, kind="api_token", provider="openai")
            gh = _ref_row(c, pid, kind="api_token", provider="github")
            slot = _ref_row(c, pid, kind="api_token", metadata={"connection_slot": "x"})
            header = _ref_row(c, pid, kind="api_token", metadata={"http_auth": True})
            foreign = _ref_row(c, other)
            assert target_binding_problem(c, pid, {"name": "ssh_key", "secret_ref_id": ssh}) is None
            assert target_binding_problem(c, pid, "env:BOSS_SSH_PROD_KEY_FILE") is None
            for bad in (model, gh, slot, header, foreign, "env:OPENAI_API_KEY", "DATABASE_URL",
                        "env:BOSS_SSH_MASTER_KEY"):
                assert target_binding_problem(c, pid, {"name": "X", "ref": bad}), bad
    finally:
        with engine.begin() as c:
            c.execute(text("DELETE FROM secret_refs WHERE project_id = :p"), {"p": other})
        purge(engine, other)


def test_a_bound_model_key_is_refused_by_the_bind_route(world):
    engine, pid = world
    try:
        with engine.begin() as c:
            model = _ref_row(c, pid, kind="api_token", provider="anthropic")
            tid = _target_row(c, pid)
        with pytest.raises(ValueError, match="not a deploy secret"):
            with engine.begin() as c:
                secrets_service.bind_secret_to_target(c, target_id=tid, name="X",
                                                      secret_ref_id=model, project_id=pid,
                                                      actor="ceo")
    finally:
        _cleanup_targets(engine, pid)


def test_a_move_keeps_only_the_new_machines_own_key(world):
    from boss_engine.services.deployment_fleet import (attach_target, move_target_to_host,
                                                       target_move_problem)

    engine, pid = world
    try:
        with engine.begin() as c:
            old_key, new_key, other = _ref_row(c, pid), _ref_row(c, pid), _ref_row(c, pid)
            hid = _host_row(c, pid, "192.0.2.99", new_key)
            bound = [{"name": "ssh_key", "secret_ref_id": old_key},
                     {"name": "kubeconfig", "secret_ref_id": other}]
            tid = _target_row(c, pid, bindings=bound)
            # PATCH-style: the same refs re-sent are refused; the new host's own key is allowed
            assert target_move_problem(c, pid, "root@192.0.2.10:22", "root@192.0.2.99:22",
                                       bound, bound)
            assert target_move_problem(c, pid, "root@192.0.2.10:22", "root@192.0.2.99:22", bound,
                                       [{"name": "ssh_key", "secret_ref_id": new_key}]) is None
            # attach (and every caller of move_target_to_host) drops what was not the new
            # machine's
            out = attach_target(c, target_id=tid, host_id=hid)
            assert out["dropped_secrets"] == ["kubeconfig", "ssh_key"]
            row = c.execute(text("SELECT target_ref, secret_refs FROM deployment_targets "
                                 "WHERE id = :i"), {"i": tid}).mappings().first()
            assert row["target_ref"].endswith("@192.0.2.99:22") and row["secret_refs"] == []
            # the same machine again: nothing is dropped
            c.execute(text("UPDATE deployment_targets SET secret_refs = CAST(:s AS JSONB) "
                           "WHERE id = :i"),
                      {"s": json.dumps([{"name": "ssh_key", "secret_ref_id": new_key}]), "i": tid})
            again = move_target_to_host(c, tid, {"id": hid, "address": "192.0.2.99",
                                                 "ssh_user": "deploy", "ssh_port": 2222})
            assert again["dropped_secrets"] == []
    finally:
        _cleanup_targets(engine, pid)
