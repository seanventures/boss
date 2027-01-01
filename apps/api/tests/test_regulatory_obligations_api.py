"""Phase 3: the obligation register over HTTP (synthetic rulebook; no model, no network).

POST /v1/regulatory/obligations/ingest, GET /v1/regulatory/obligations[/{id}|/rulebooks|/diff].
"""
from __future__ import annotations

import base64
import uuid

from sqlalchemy import text

from boss_engine.services.regulatory import synthetic

HOME = "boss-dogfood"
ACTOR = "ceo"
URL = "/v1/regulatory/obligations"


def _new_project(engine, permissions) -> str:
    from apps.api.app import main as api_main

    project_id = f"obl-api-{uuid.uuid4().hex[:10]}"
    with engine.begin() as connection:
        workspace_id = connection.execute(
            text("SELECT workspace_id FROM projects WHERE id = :id"), {"id": HOME}).scalar_one()
        connection.execute(
            text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:id, :w, :id, :id)"),
            {"id": project_id, "w": workspace_id})
        api_main.members.upsert_member(
            connection, project_id=project_id, member_id=ACTOR, display_name="CEO", member_type="human",
            role_keys=[], permissions=permissions, actor=ACTOR)
    return project_id


def _body(project_id, version, fmt="pdf", **extra):
    return {"project_id": project_id, "actor": ACTOR, "step_up": "confirmed",
            "filename": f"rulebook-v{version}.{fmt}", "rulebook_id": synthetic.RULEBOOK_ID,
            "content_base64": base64.b64encode(synthetic.rulebook_bytes(version, fmt)).decode(), **extra}


def test_ingest_two_versions_then_list_get_and_diff(client, engine):
    pid = _new_project(engine, ["knowledge:manage", "knowledge:read"])
    first = client.post(f"{URL}/ingest", json=_body(pid, "1.0"))
    assert first.status_code == 200, first.text
    assert first.json()["obligation_count"] == 7 and first.json()["diff"] is None
    second = client.post(f"{URL}/ingest", json=_body(pid, "2.0", "html"))
    assert second.status_code == 200, second.text
    assert second.json()["diff"]["summary"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 5}

    q = {"project_id": pid, "actor": ACTOR}
    listed = client.get(URL, params=q).json()
    assert listed["total"] == 7 and {o["version"] for o in listed["obligations"]} == {"2.0"}
    old = client.get(URL, params={**q, "version": "1.0", "type": "permission"}).json()
    assert [o["key"] for o in old["obligations"]] == ["3.2"]
    one = client.get(f"{URL}/{old['obligations'][0]['id']}", params=q)
    assert one.status_code == 200 and one.json()["type"] == "permission"
    books = client.get(f"{URL}/rulebooks", params=q).json()["rulebooks"]
    assert [b["version"] for b in books] == ["2.0", "1.0"]
    diff = client.get(f"{URL}/diff", params={**q, "rulebook_id": synthetic.RULEBOOK_ID,
                                             "from_version": "1.0", "to_version": "2.0"})
    assert diff.status_code == 200
    assert [o["key"] for o in diff.json()["added"]] == ["3.4"]
    assert [c["key"] for c in diff.json()["changed"]] == ["2.1"]


def test_refusals_are_in_words_and_reads_need_only_read(client, engine):
    pid = _new_project(engine, ["knowledge:manage", "knowledge:read"])
    no_step = client.post(f"{URL}/ingest", json={**_body(pid, "1.0"), "step_up": None})
    assert no_step.status_code == 422
    torn = client.post(f"{URL}/ingest", json={**_body(pid, "1.0"), "content_base64": "%%%"})
    assert torn.status_code == 422
    junk = client.post(f"{URL}/ingest", json={**_body(pid, "1.0"), "content_base64":
                                              base64.b64encode(b"nothing here").decode(), "filename": "x.txt"})
    assert junk.status_code == 422 and "version" in junk.json()["detail"].lower()
    q = {"project_id": pid, "actor": ACTOR}
    assert client.get(f"{URL}/kgn_missing", params=q).status_code in (404, 422)
    client.post(f"{URL}/ingest", json=_body(pid, "1.0"))
    missing = client.get(f"{URL}/diff", params={**q, "rulebook_id": synthetic.RULEBOOK_ID,
                                                "from_version": "1.0", "to_version": "9.0"})
    assert missing.status_code == 404
    assert client.get(URL, params={**q, "type": "bogus"}).status_code == 422


def test_a_reader_cannot_ingest(client, engine):
    pid = _new_project(engine, ["knowledge:read"])
    denied = client.post(f"{URL}/ingest", json=_body(pid, "1.0"))
    assert denied.status_code in (401, 403), denied.text
    assert client.get(URL, params={"project_id": pid, "actor": ACTOR}).status_code in (200, 422)
