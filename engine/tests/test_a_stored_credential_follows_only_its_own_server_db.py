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
