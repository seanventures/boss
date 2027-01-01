"""Portable workflow export / import over HTTP (G2, routers/workflow_io.py).

The rules are the engine's (services/workflow_io.py, pinned in
engine/tests/test_a_workflow_travels_as_a_portable_document.py); these pin the doors: a
workflow exports as a boss-workflow.v1 document with its checksum; the import preview answers
without writing; the import is idempotent over HTTP too; a tampered document is 422 with the
checksum sentence; a blocked import is 409 carrying the preview; a workflow that does not
exist is 404.
"""
from uuid import uuid4

import pytest
from sqlalchemy import text

from boss_engine.services import workflows

PROJECT = "boss-dogfood"


@pytest.fixture
def workflow_key(engine):
    key = f"wfio_{uuid4().hex[:10]}"
    with engine.begin() as c:
        definition = workflows.create_definition(
            c, project_id=PROJECT, workflow_key=key, name=f"Portable {key}",
            description="travels", actor="ceo", namespace=workflows.PRODUCT_NAMESPACE)
        workflows.publish_version(
            c, project_id=PROJECT, definition_id=definition["id"], actor="ceo",
            spec={"entry_step": "a", "steps": [
                {"id": "a", "kind": "task", "next": ["gate"]},
                {"id": "gate", "kind": "decision", "question": "Go on?", "captain": "human",
                 "binding": {}, "next": ["b"]},
                {"id": "b", "kind": "task"},
            ]})
    yield key
    with engine.begin() as c:
        c.execute(text("DELETE FROM workflow_versions WHERE project_id = :p AND "
                       "workflow_definition_id IN (SELECT id FROM workflow_definitions "
                       "WHERE project_id = :p AND workflow_key LIKE 'wfio_%')"), {"p": PROJECT})
        c.execute(text("DELETE FROM workflow_definitions WHERE project_id = :p AND "
                       "workflow_key LIKE 'wfio_%'"), {"p": PROJECT})


def _export(client, key):
    response = client.get(f"/v1/projects/{PROJECT}/workflows/{key}/export")
    assert response.status_code == 200, response.text
    return response.json()


def test_a_workflow_exports_as_a_checksummed_document(client, workflow_key):
    document = _export(client, workflow_key)
    assert document["format"] == "boss-workflow.v1"
    assert document["checksum"].startswith("sha256:")
    assert document["workflow"]["workflow_key"] == workflow_key
    assert [g["kind"] for g in document["gates"]] == ["decision"]

    missing = client.get(f"/v1/projects/{PROJECT}/workflows/no_such_workflow/export")
    assert missing.status_code == 404


def test_the_preview_answers_without_writing_and_the_import_is_idempotent(
        client, engine, workflow_key):
    document = _export(client, workflow_key)
    # The same key must not collide with the source definition, so import as a renamed copy.
    copy_key = f"wfio_copy_{uuid4().hex[:8]}"
    document["workflow"]["workflow_key"] = copy_key
    from boss_engine.services import workflow_io
    document["checksum"] = workflow_io.document_checksum(document)

    preview = client.post(f"/v1/projects/{PROJECT}/workflows/import/preview",
                          json={"document": document})
    assert preview.status_code == 200, preview.text
    assert preview.json()["ok"] is True
    assert preview.json()["would_publish"] == {"ok": True, "result": "created"}
    with engine.begin() as c:
        assert c.execute(text("SELECT count(*) FROM workflow_definitions WHERE "
                              "project_id = :p AND workflow_key = :k"),
                         {"p": PROJECT, "k": copy_key}).scalar() == 0, "the preview wrote"

    first = client.post(f"/v1/projects/{PROJECT}/workflows/import",
                        json={"actor": "ceo", "document": document})
    assert first.status_code == 200, first.text
    assert first.json()["result"] == "created"
    second = client.post(f"/v1/projects/{PROJECT}/workflows/import",
                         json={"actor": "ceo", "document": document})
    assert second.status_code == 200, second.text
    assert second.json()["result"] == "unchanged"
    assert second.json()["version_id"] == first.json()["version_id"]
    with engine.begin() as c:
        assert c.execute(text("SELECT count(*) FROM workflow_definitions WHERE "
                              "project_id = :p AND workflow_key = :k"),
                         {"p": PROJECT, "k": copy_key}).scalar() == 1


def test_a_tampered_document_is_422_and_a_blocked_import_is_409_with_the_preview(
        client, engine, workflow_key):
    document = _export(client, workflow_key)
    tampered = dict(document)
    tampered["workflow"] = {**document["workflow"], "name": "Edited by hand"}
    refused = client.post(f"/v1/projects/{PROJECT}/workflows/import",
                          json={"actor": "ceo", "document": tampered})
    assert refused.status_code == 422
    assert "checksum" in refused.text

    from boss_engine.services import workflow_io
    blocked_doc = dict(document)
    blocked_doc["workflow"] = {
        **document["workflow"], "workflow_key": f"wfio_blocked_{uuid4().hex[:8]}",
        "spec": {**document["workflow"]["spec"], "steps": [
            {**s, "captain": "no_such_role_key"} if s["id"] == "a" else s
            for s in document["workflow"]["spec"]["steps"]]}}
    blocked_doc["requires"] = {**document["requires"], "roles": ["no_such_role_key"]}
    blocked_doc["checksum"] = workflow_io.document_checksum(blocked_doc)
    blocked = client.post(f"/v1/projects/{PROJECT}/workflows/import",
                          json={"actor": "ceo", "document": blocked_doc})
    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    assert detail["preview"]["unknown_roles"] == ["no_such_role_key"]
    with engine.begin() as c:
        assert c.execute(text("SELECT count(*) FROM workflow_definitions WHERE "
                              "project_id = :p AND workflow_key = :k"),
                         {"p": PROJECT,
                          "k": blocked_doc["workflow"]["workflow_key"]}).scalar() == 0


def test_a_hostile_document_is_refused_at_the_door(client, workflow_key):
    """A request body whose identifiers carry path, URL or newline shapes is 422 at preview
    and at import, before the publish machinery ever sees a string of it."""
    from boss_engine.services import workflow_io
    document = _export(client, workflow_key)
    hostile = dict(document)
    hostile["requires"] = {**document["requires"], "roles": ["../../etc/passwd"]}
    hostile["workflow"] = {**document["workflow"], "name": "ok\r\nFORGED entry"}
    hostile["checksum"] = workflow_io.document_checksum(hostile)
    for route in ("import/preview", "import"):
        refused = client.post(f"/v1/projects/{PROJECT}/workflows/{route}",
                              json={"actor": "ceo", "document": hostile})
        assert refused.status_code == 422, refused.text
