"""A config target is added through one route the console and the CLI both use.

AMEX video 2 practice run (wfr_1e86613cedad4cdcaa6d): production failed for want of a
production config target, and the only way to make one was an MCP tool named on the panel
("create_config_target makes one"). POST /v1/projects/{project_id}/config-targets is what
Infra › Fleet › + Add › App target › Config folder and `boss targets add config` call.
"""

from uuid import uuid4

from sqlalchemy import text

from apps.api.app import main as api_main


HOME = "boss-dogfood"


def test_a_config_target_is_created_and_listed(client, engine, tmp_path, monkeypatch):
    monkeypatch.setattr(api_main.settings, "config_deploy_roots", str(tmp_path))
    (tmp_path / "production").mkdir()
    app = f"Gateway {uuid4().hex[:8]}"
    created = client.post(f"/v1/projects/{HOME}/config-targets", json={
        "actor": "ceo", "app_name": app, "environment": "production",
        "directory": str(tmp_path / "production"), "health_url": "http://127.0.0.1:9/readyz"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["ok"] is True and body["environment"] == "production"
    assert isinstance(body.get("resumed"), list)
    with engine.begin() as c:
        row = c.execute(text("SELECT target_kind, status, environment FROM deployment_targets "
                             "WHERE id = :i"), {"i": body["target_id"]}).mappings().one()
    assert dict(row) == {"target_kind": "config_dir", "status": "active",
                         "environment": "production"}


def test_a_refusal_says_what_is_wrong_and_what_to_do(client, tmp_path, monkeypatch):
    monkeypatch.setattr(api_main.settings, "config_deploy_roots", str(tmp_path / "allowed"))
    refused = client.post(f"/v1/projects/{HOME}/config-targets", json={
        "actor": "ceo", "app_name": f"Gateway {uuid4().hex[:8]}", "environment": "staging",
        "directory": "/etc/elsewhere", "health_url": "http://127.0.0.1:9/readyz"})
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert detail["headline"] and detail["message"].startswith(detail["headline"])
