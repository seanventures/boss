"""A stored or env credential follows only its own server — the HTTP surface of the five paths
(telemetry query and sources, the Kubernetes graph walk, secret upload with the HTTP-auth option,
deployment target edits). The rules themselves are pinned in
engine/tests/test_a_stored_credential_follows_only_its_own_server*.py."""
from uuid import uuid4

import pytest
from sqlalchemy import text

from apps.api.app.services import graph_walkers as gw
from apps.api.app.services import telemetry_connectors as tc

PID = "boss-dogfood"
ACTOR = "executive_console"
FOREIGN = "https://collector.example.test"


@pytest.fixture()
def no_wire(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("nothing may be sent for a refused credential")

    monkeypatch.delenv("BOSS_CREDENTIAL_HOSTS", raising=False)
    monkeypatch.setattr(tc, "_http_json", refuse)
    monkeypatch.setattr(tc, "_http_json_post", refuse)
    monkeypatch.setattr(gw, "_http_json", refuse)


@pytest.mark.parametrize("source", [
    {"kind": "prometheus", "base_url": FOREIGN, "bearer_env": "DATABASE_URL"},
    {"kind": "loki", "base_url": FOREIGN, "bearer_env": "SOME_SERVER_TOKEN"},
    {"kind": "datadog", "base_url": FOREIGN},
    {"kind": "pagerduty", "base_url": FOREIGN, "token_env": "GITHUB_TOKEN"},
])
def test_a_telemetry_query_never_sends_a_server_credential_to_the_url_it_names(
        client, no_wire, source):
    r = client.post("/v1/telemetry/query", json={
        "project_id": PID, "actor": ACTOR, "kind": "metrics", "query": "up",
        "window": {"start": 0, "end": 1}, "source": source})
    assert r.status_code == 422, r.text
    assert "collector.example.test" in r.json()["detail"] or "never leave" in r.json()["detail"]


def test_a_telemetry_source_with_a_misdirected_credential_is_not_saved(client, no_wire):
    name = f"prom-{uuid4().hex[:6]}"
    r = client.post("/v1/reliability/sources", json={
        "project_id": PID, "actor": ACTOR, "kind": "prometheus", "name": name,
        "config": {"base_url": FOREIGN, "bearer_env": "DATABASE_URL"}})
    assert r.status_code == 422, r.text
    listed = client.get("/v1/reliability/sources", params={"project_id": PID}).json()["items"]
    assert not any(s["name"] == name for s in listed)


def test_the_datadog_and_pagerduty_defaults_still_reach_their_vendors(client, monkeypatch):
    monkeypatch.setenv("DD_API_KEY", "dd-api-key-for-the-test-0001")
    monkeypatch.setenv("DD_APP_KEY", "dd-app-key-for-the-test-0001")
    monkeypatch.setattr(tc, "_http_json_post", lambda url, body, headers=None: {"data": []})
    r = client.post("/v1/telemetry/query", json={
        "project_id": PID, "actor": ACTOR, "kind": "logs", "query": "*",
        "window": {"start": 0, "end": 1}, "source": {"kind": "datadog"}})
    assert r.status_code == 200, r.text


def test_a_kubernetes_walk_refuses_a_token_for_an_unlisted_api_server(client, no_wire):
    r = client.post("/v1/reliability/graph/walk", json={
        "project_id": PID, "actor": ACTOR, "walker": "kubernetes",
        "config": {"base_url": FOREIGN, "bearer_env": "DATABASE_URL"}})
    assert r.status_code == 422, r.text


def test_a_secret_marked_for_http_auth_names_its_server(client):
    body = {"project_id": PID, "actor": ACTOR, "name": f"gw_{uuid4().hex[:6]}",
            "value": "gateway-key-for-the-test", "secret_kind": "api_token",
            "backend": "database", "http_auth": True}
    r = client.post("/v1/secrets", json=body)
    assert r.status_code == 422 and "one server" in r.text, r.text


@pytest.fixture()
def target(engine):
    tid = f"deptgt_cd_{uuid4().hex[:10]}"
    key = f"sref_{uuid4().hex[:12]}"
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO secret_refs (id, project_id, scope_id, ref_kind, ref_key, secret_kind, "
            "storage_backend, created_by, metadata) VALUES (:i, :p, :p, 'database', :k, "
            "'private_key', 'database', 'test', '{}'::jsonb)"), {"i": key, "p": PID, "k": f"tgt/{key}"})
        c.execute(text(
            "INSERT INTO deployment_targets (id, project_id, app_name, repo, environment, "
            "target_kind, target_ref, secret_refs, created_by) VALUES (:i, :p, :a, 'r', "
            "'staging', 'ssh', 'root@192.0.2.10:22', CAST(:s AS JSONB), 'seed')"),
            {"i": tid, "p": PID, "a": f"app-{tid[-6:]}",
             "s": '[{"name": "ssh_key", "secret_ref_id": "%s"}]' % key})
    yield tid
    with engine.begin() as c:
        c.execute(text("DELETE FROM deployment_targets WHERE id = :i"), {"i": tid})
        c.execute(text("DELETE FROM secret_refs WHERE id = :i"), {"i": key})


def _target(engine, tid):
    with engine.connect() as c:
        return dict(c.execute(text("SELECT target_ref, secret_refs FROM deployment_targets "
                                   "WHERE id = :i"), {"i": tid}).mappings().first())


def test_a_target_moved_to_another_host_does_not_take_its_bound_secrets(client, engine, target):
    moved = client.patch(f"/v1/deployment-targets/{target}",
                         json={"actor": ACTOR, "target_ref": "root@192.0.2.99:22"})
    assert moved.status_code == 409, moved.text
    assert "192.0.2.99" in moved.json()["detail"] and "secret_refs" in moved.json()["detail"]
    assert _target(engine, target)["target_ref"] == "root@192.0.2.10:22"

    resent = client.patch(f"/v1/deployment-targets/{target}",
                          json={"actor": ACTOR, "target_ref": "root@192.0.2.99:22",
                                "secret_refs": _target(engine, target)["secret_refs"]})
    assert resent.status_code == 409, resent.text      # re-sending the same refs is not a proof
    assert _target(engine, target)["target_ref"] == "root@192.0.2.10:22"

    same_host = client.patch(f"/v1/deployment-targets/{target}",
                             json={"actor": ACTOR, "target_ref": "deploy@192.0.2.10:2222"})
    assert same_host.status_code == 200, same_host.text

    rebound = client.patch(f"/v1/deployment-targets/{target}",
                           json={"actor": ACTOR, "target_ref": "root@192.0.2.99:22",
                                 "secret_refs": []})
    assert rebound.status_code == 200, rebound.text
    row = _target(engine, target)
    assert row["target_ref"] == "root@192.0.2.99:22" and row["secret_refs"] == []


def test_a_target_edit_that_does_not_move_it_still_works(client, engine, target):
    r = client.patch(f"/v1/deployment-targets/{target}", json={"actor": ACTOR, "app_port": 8080})
    assert r.status_code == 200, r.text
    assert _target(engine, target)["secret_refs"]


def test_a_model_key_is_never_bound_to_a_target(client, engine, target):
    ref = f"sref_{uuid4().hex[:12]}"
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO secret_refs (id, project_id, scope_id, ref_kind, ref_key, provider, "
            "secret_kind, storage_backend, created_by, metadata) VALUES (:i, :p, :p, 'database', "
            ":k, 'openai', 'api_token', 'database', 'test', '{}'::jsonb)"),
            {"i": ref, "p": PID, "k": f"tgt/{ref}"})
    try:
        r = client.patch(f"/v1/deployment-targets/{target}",
                         json={"actor": ACTOR, "secret_refs": [{"name": "X", "ref": ref}]})
        assert r.status_code == 422 and "not a deploy secret" in r.text, r.text
    finally:
        with engine.begin() as c:
            c.execute(text("DELETE FROM secret_refs WHERE id = :i"), {"i": ref})
