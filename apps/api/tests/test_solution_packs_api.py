"""Solution Packs over HTTP (G1, docs/packs/FORMAT.md): install → status → upgrade (the 3-way
overlay merge, conflicts REPORTED) → uninstall (retention keep vs purge); a tampered pack is
refused with a clear error; only an owner/admin may write (pack:install); and every operation,
refusals included, lands in the audit trail (the events table)."""
from __future__ import annotations

import copy
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.api.app import main
from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.packs import load_manifest_yaml, seal

REPO_ROOT = Path(__file__).resolve().parents[3]
HELLO_PACK = REPO_ROOT / "examples" / "packs" / "hello-pack" / "boss-pack.yaml"


def _manifest_yaml() -> str:
    return HELLO_PACK.read_text()


def _v2_yaml(*, key: str | None = None) -> str:
    """The hello pack one version on: the bulk-send limit's default moves 10 -> 50."""
    manifest = load_manifest_yaml(_manifest_yaml())
    new = copy.deepcopy(manifest)
    new["pack"]["version"] = "2.0.0"
    new["overlay_schema"]["limits"]["keys"]["bulk_send_limit_usd"]["default"] = 50
    return yaml.safe_dump(seal(new, key=key))


def _project(engine) -> str:
    """A project of its own per test: the suite's table resets never race these rows."""
    tag = uuid4().hex[:10]
    org, ws, project = f"org_packs_{tag}", f"ws_packs_{tag}", f"packs-{tag}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, :o)"), {"o": org})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, :w)"),
                  {"w": ws, "o": org})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:p, :w, :p, :p)"), {"p": project, "w": ws})
    return project


def _events(engine, project: str, event_type: str) -> list[dict]:
    with engine.begin() as c:
        rows = c.execute(text(
            "SELECT event_type, actor, entity_type, entity_id, data FROM events "
            "WHERE project_id = :p AND event_type = :t ORDER BY created_at"),
            {"p": project, "t": event_type}).mappings().all()
    return [dict(r) for r in rows]


def test_install_status_upgrade_with_reported_conflict_then_uninstall(client, engine):
    project = _project(engine)
    installed = client.post("/v1/solution-packs/install", json={
        "project_id": project, "manifest_yaml": _manifest_yaml(),
        "overlay": {"limits": {"bulk_send_limit_usd": 25}}})
    assert installed.status_code == 201, installed.text
    body = installed.json()
    assert (body["pack_id"], body["pack_version"], body["status"]) == \
        ("hello-pack", "1.0.0", "installed")
    assert body["effective_config"]["limits"]["bulk_send_limit_usd"] == 25
    assert body["effective_config"]["branding"]["product_name"] == "Greetings Desk"

    listed = client.get("/v1/solution-packs", params={"project_id": project})
    assert listed.status_code == 200, listed.text
    assert [i["pack_id"] for i in listed.json()["items"]] == ["hello-pack"]

    again = client.post("/v1/solution-packs/install", json={
        "project_id": project, "manifest_yaml": _manifest_yaml()})
    assert again.status_code == 409, again.text

    # Upgrade: the new version changes the very default the customer overrode -> the override
    # is kept and the clash is REPORTED on the row, in the response and in the audit trail.
    upgraded = client.post("/v1/solution-packs/hello-pack/upgrade", json={
        "project_id": project, "manifest_yaml": _v2_yaml()})
    assert upgraded.status_code == 200, upgraded.text
    up = upgraded.json()
    assert up["pack_version"] == "2.0.0"
    assert up["effective_config"]["limits"]["bulk_send_limit_usd"] == 25  # kept
    assert [c["kind"] for c in up["conflicts"]] == ["changed_default"]
    conflict = up["conflicts"][0]
    assert conflict["path"] == "limits.bulk_send_limit_usd"
    assert (conflict["base_value"], conflict["new_value"], conflict["overlay_value"]) == (10, 50, 25)

    status = client.get("/v1/solution-packs/hello-pack/status", params={"project_id": project})
    assert status.status_code == 200, status.text
    assert status.json()["conflicts"] == up["conflicts"]

    # Uninstall keeping the data: the row stays, marked uninstalled; a reinstall revives it.
    kept = client.post("/v1/solution-packs/hello-pack/uninstall", json={
        "project_id": project, "retention": "keep"})
    assert kept.status_code == 200, kept.text
    assert kept.json()["status"] == "uninstalled"
    assert client.get("/v1/solution-packs/hello-pack/status",
                      params={"project_id": project}).json()["status"] == "uninstalled"

    revived = client.post("/v1/solution-packs/install", json={
        "project_id": project, "manifest_yaml": _manifest_yaml()})
    assert revived.status_code == 201, revived.text

    # ... and purging deletes the row.
    purged = client.post("/v1/solution-packs/hello-pack/uninstall", json={
        "project_id": project, "retention": "purge"})
    assert purged.status_code == 200, purged.text
    assert purged.json()["status"] == "purged"
    gone = client.get("/v1/solution-packs/hello-pack/status", params={"project_id": project})
    assert gone.status_code == 404, gone.text
    with engine.begin() as c:
        assert c.execute(text("SELECT 1 FROM solution_pack_installs WHERE project_id = :p"),
                         {"p": project}).first() is None

    # Every operation was audited.
    assert len(_events(engine, project, "solution_pack.installed")) == 2
    upgrade_events = _events(engine, project, "solution_pack.upgraded")
    assert len(upgrade_events) == 1
    assert upgrade_events[0]["data"]["conflicts"][0]["path"] == "limits.bulk_send_limit_usd"
    retentions = [e["data"]["retention"]
                  for e in _events(engine, project, "solution_pack.uninstalled")]
    assert retentions == ["keep", "purge"]


def test_a_tampered_pack_is_refused_with_a_clear_error_and_audited(client, engine):
    project = _project(engine)
    tampered = _manifest_yaml().replace("maker_checker:\n    enabled: true",
                                        "maker_checker:\n    enabled: false")
    assert tampered != _manifest_yaml()  # the guardrail really was bent
    refused = client.post("/v1/solution-packs/install", json={
        "project_id": project, "manifest_yaml": tampered})
    assert refused.status_code == 422, refused.text
    body = refused.json()
    assert body["error"] == "pack_integrity_refused"
    assert "checksum mismatch" in body["detail"]
    assert client.get("/v1/solution-packs",
                      params={"project_id": project}).json()["items"] == []
    refusals = _events(engine, project, "solution_pack.refused")
    assert len(refusals) == 1 and refusals[0]["data"]["operation"] == "install"
    assert refusals[0]["data"]["reason_code"] == "pack_integrity_refused"


def test_an_invalid_manifest_reports_every_finding(client, engine):
    project = _project(engine)
    manifest = load_manifest_yaml(_manifest_yaml())
    del manifest["guardrails"]
    manifest["pack"]["version"] = "nope"
    refused = client.post("/v1/solution-packs/install", json={
        "project_id": project, "manifest_yaml": yaml.safe_dump(manifest)})
    assert refused.status_code == 422, refused.text
    body = refused.json()
    assert body["error"] == "pack_invalid"
    assert any("guardrails" in e for e in body["detail"])
    assert any("$.pack.version" in e for e in body["detail"])


def test_an_overlay_outside_the_packs_schema_is_refused(client, engine):
    project = _project(engine)
    refused = client.post("/v1/solution-packs/install", json={
        "project_id": project, "manifest_yaml": _manifest_yaml(),
        "overlay": {"limits": {"surprise_limit": 5}}})
    assert refused.status_code == 422, refused.text
    body = refused.json()
    assert body["error"] == "overlay_invalid"
    assert any("surprise_limit" in e for e in body["detail"])


def test_inspect_is_a_dry_run(client, engine):
    project = _project(engine)
    inspected = client.post("/v1/solution-packs/inspect", json={
        "project_id": project, "manifest_yaml": _manifest_yaml()})
    assert inspected.status_code == 200, inspected.text
    body = inspected.json()
    assert body["valid"] is True and body["integrity"] == "ok"
    assert body["summary"]["pack_id"] == "hello-pack"
    assert body["summary"]["overlay_sections"] == [
        "branding", "fields", "forms", "integrations", "limits", "roles", "rules"]
    assert client.get("/v1/solution-packs",
                      params={"project_id": project}).json()["items"] == []


def test_a_signature_is_required_and_verified_when_the_install_holds_a_key(
        client, engine, monkeypatch):
    project = _project(engine)
    monkeypatch.setenv("BOSS_PACK_VERIFY_KEY", "a-test-only-pack-signing-key")
    unsigned = client.post("/v1/solution-packs/install", json={
        "project_id": project, "manifest_yaml": _manifest_yaml()})
    assert unsigned.status_code == 422, unsigned.text
    assert unsigned.json()["error"] == "pack_integrity_refused"
    manifest = load_manifest_yaml(_manifest_yaml())
    signed_yaml = yaml.safe_dump(seal(manifest, key="a-test-only-pack-signing-key"))
    signed = client.post("/v1/solution-packs/install", json={
        "project_id": project, "manifest_yaml": signed_yaml})
    assert signed.status_code == 201, signed.text


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    return IdentityWorld.create(engine)


@pytest.fixture
def id_client():
    return TestClient(main.app, raise_server_exceptions=False)


def test_only_an_owner_or_admin_installs_upgrades_or_uninstalls(world, id_client):
    viewer = world.person(f"packs-viewer-{uuid4().hex[:4]}")
    world.bind(viewer, "viewer")
    operator = world.person(f"packs-operator-{uuid4().hex[:4]}")
    world.bind(operator, "operator", project=world.project_a)
    admin = world.person(f"packs-admin-{uuid4().hex[:4]}")
    world.bind(admin, "admin")
    install_body = {"project_id": world.project_a, "manifest_yaml": _manifest_yaml()}

    for person in (viewer, operator):  # neither holds pack:install
        with world.acting_as(world.ctx(person)):
            refused = id_client.post("/v1/solution-packs/install", json=install_body)
        assert refused.status_code == 403, refused.text

    with world.acting_as(world.ctx(admin)):
        installed = id_client.post("/v1/solution-packs/install", json=install_body)
        assert installed.status_code == 201, installed.text

    with world.acting_as(world.ctx(viewer)):  # a viewer may read...
        listed = id_client.get("/v1/solution-packs", params={"project_id": world.project_a})
        assert listed.status_code == 200, listed.text
        assert [i["pack_id"] for i in listed.json()["items"]] == ["hello-pack"]
        # ...but not upgrade or uninstall
        refused = id_client.post("/v1/solution-packs/hello-pack/uninstall", json={
            "project_id": world.project_a, "retention": "keep"})
        assert refused.status_code == 403, refused.text
        refused = id_client.post("/v1/solution-packs/hello-pack/upgrade", json={
            "project_id": world.project_a, "manifest_yaml": _v2_yaml()})
        assert refused.status_code == 403, refused.text

    with world.acting_as(world.ctx(admin)):
        removed = id_client.post("/v1/solution-packs/hello-pack/uninstall", json={
            "project_id": world.project_a, "retention": "purge"})
        assert removed.status_code == 200, removed.text
