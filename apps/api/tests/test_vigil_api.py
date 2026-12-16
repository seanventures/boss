"""Operation Vigil S1 through the HTTP surface and the engine, on a real database (BOSSAPP-1675):
the region catalogue (CRUD, groups, rules, discovery, selector order, restricted groups), Vigil
settings (org defaults, effective merge, history), the run index and its files streamed from the
store, legal hold, retention, and the Operations project."""
from __future__ import annotations

import itertools
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from boss_engine.config import get_settings
from boss_engine.vigil import operations, regions, runs, settings_store
from boss_engine.vigil.store import LocalStore, read_manifest
from boss_engine.vigil.store import retention

PROJECT = "boss-dogfood"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
P1 = (NOW - timedelta(days=7), NOW)
_VERSIONS = itertools.count(1)


@pytest.fixture()
def org(engine):
    org_id = str(get_settings().default_org_id)

    def wipe():
        with engine.begin() as c:
            for t in ("vigil_runs", "vigil_regions", "vigil_region_groups", "vigil_settings"):
                c.execute(text(f"DELETE FROM {t} WHERE org_id = :o"), {"o": org_id})
    wipe()
    yield org_id
    wipe()


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "vigil_store", "local")
    monkeypatch.setattr(get_settings(), "vigil_root", str(tmp_path / "vigil"))
    return LocalStore(get_settings().vigil_root_path)


# ── regions, groups, rules ──────────────────────────────────────────────────────────────────

def test_regions_crud_and_a_person_s_edit_is_manual(client, org):
    made = client.post("/v1/vigil/regions", json={"key": "us-east-1", "tier": 0,
                                                  "traffic_weight": 50})
    assert made.status_code == 201, made.text
    assert made.json()["region"]["manual_fields"] == ["tier"]
    assert client.post("/v1/vigil/regions", json={"key": "us-east-1"}).status_code == 409
    assert client.post("/v1/vigil/regions", json={"key": "../etc"}).status_code == 422
    assert client.post("/v1/vigil/regions", json={"key": "x", "tier": 7}).status_code == 422
    patched = client.patch("/v1/vigil/regions/us-east-1",
                           json={"display_name": "N. Virginia", "status": "draining"})
    assert patched.status_code == 200, patched.text
    region = patched.json()["region"]
    assert region["display_name"] == "N. Virginia" and region["status"] == "draining"
    assert region["manual_fields"] == ["display_name", "status", "tier"]
    handed_back = client.patch("/v1/vigil/regions/us-east-1", json={"manual_fields": []})
    assert handed_back.json()["region"]["manual_fields"] == []
    assert client.patch("/v1/vigil/regions/nope", json={"tier": 1}).status_code == 404
    listed = client.get("/v1/vigil/regions").json()["regions"]
    assert [r["key"] for r in listed] == ["us-east-1"]
    assert client.delete("/v1/vigil/regions/us-east-1").status_code == 200
    assert client.delete("/v1/vigil/regions/us-east-1").status_code == 404


def test_groups_rules_discovery_and_the_selector_order(client, org):
    # sort is the groups' priority: a region in several takes the first one's tier.
    for g in ({"name": "Top 2", "tier": 0, "sort": 0, "rule": {"kind": "top_traffic", "n": 2}},
              {"name": "EU", "tier": 2, "sort": 2, "rule": {"kind": "regex", "pattern": "^eu-"}},
              {"name": "Build-out", "tier": 3, "sort": 3,
               "rule": {"kind": "status", "in": ["building"]}},
              {"name": "Newest regions", "tier": 1, "sort": 1}):
        r = client.post("/v1/vigil/groups", json=g)
        assert r.status_code == 201, r.text
    assert client.post("/v1/vigil/groups", json={"name": "Bad", "rule": {"kind": "regex",
                                                                         "pattern": "("}}
                       ).status_code == 422
    found = client.post("/v1/vigil/regions/discover", json={"values": [
        "us-east-1", "eu-west-1", "eu-central-1", {"key": "ap-south-1", "labels": {"geo": "ap"}},
        "../bad", "eu-north-9"]})
    assert found.status_code == 200, found.text
    body = found.json()
    assert body["added"] == ["ap-south-1", "eu-central-1", "eu-north-9", "eu-west-1",
                             "us-east-1"] and body["invalid"] == 1
    # v1.5.3: new regions land in a new group for the day; the rules below still place them.
    day = body["into"]["group"]
    assert day.startswith("Discovered ") and body["into"]["create"] is True

    def ruled(groups):
        return [g for g in groups if g != day]
    # Discovery again: nothing new, last_seen refreshed, nothing a person set is touched.
    again = client.post("/v1/vigil/regions/discover", json={"values": ["us-east-1"]}).json()
    assert again["added"] == [] and again["seen"] == 1
    client.patch("/v1/vigil/regions/eu-north-9", json={"status": "building"})
    client.patch("/v1/vigil/regions/ap-south-1", json={"groups": ["Newest regions"]})
    with_engine_weights = {"us-east-1": 100, "eu-west-1": 80, "eu-central-1": 5, "ap-south-1": 70,
                           "eu-north-9": 1}
    from boss_engine.db import begin

    with begin() as c:
        assert regions.set_traffic_weights(c, org, with_engine_weights) == 5
    applied = client.post("/v1/vigil/groups/apply-rules")
    assert applied.status_code == 200, applied.text
    by_key = {r["key"]: r for r in client.get("/v1/vigil/regions").json()["regions"]}
    assert ruled(by_key["us-east-1"]["groups"]) == ["Top 2"] and by_key["us-east-1"]["tier"] == 0
    assert ruled(by_key["eu-west-1"]["groups"]) == ["EU", "Top 2"] and by_key["eu-west-1"]["tier"] == 0
    assert ruled(by_key["eu-north-9"]["groups"]) == ["Build-out", "EU"]
    # A person's groups win over the rules (ap-south-1 is third by traffic, in no rule group).
    assert by_key["ap-south-1"]["groups"] == ["Newest regions"] and by_key["ap-south-1"]["tier"] == 1

    client.patch("/v1/vigil/regions/eu-central-1", json={"status": "retired"})
    everything = client.post("/v1/vigil/regions/resolve", json={"selector": {"all": True}}).json()
    assert [r["key"] for r in everything["regions"]] == [
        "us-east-1", "eu-west-1", "ap-south-1", "eu-north-9"]      # tier, then traffic, key
    assert everything["count"] == 4 and everything["by_tier"] == {"0": 2, "1": 1, "2": 1}
    picked = client.post("/v1/vigil/regions/resolve", json={"selector": {
        "groups": ["EU"], "include": ["ap-south-1", "eu-central-1", "nowhere-1"],
        "exclude": ["eu-north-9"]}}).json()
    # eu-central-1 is retired: never collected, even when included by name.
    assert [r["key"] for r in picked["regions"]] == ["eu-west-1", "ap-south-1"]
    assert picked["unknown"] == ["eu-central-1", "nowhere-1"]
    tiers = client.post("/v1/vigil/regions/resolve", json={"selector": {"max_tier": 1}}).json()
    assert [r["key"] for r in tiers["regions"]] == ["us-east-1", "eu-west-1", "ap-south-1"]
    narrowed = client.post("/v1/vigil/regions/resolve",
                           json={"selector": {"groups": ["EU"], "tiers": [0]}}).json()
    assert [r["key"] for r in narrowed["regions"]] == ["eu-west-1"]
    assert client.post("/v1/vigil/regions/resolve",
                       json={"selector": {"region": "x"}}).status_code == 422
    # Deleting a group takes it off its regions.
    assert client.delete("/v1/vigil/groups/EU").status_code == 200
    assert "EU" not in client.get("/v1/vigil/regions").json()["regions"][1]["groups"]


def test_a_restricted_group_and_its_regions_are_hidden_without_the_permission(client, org):
    assert client.post("/v1/vigil/groups", json={
        "name": "Restricted", "restricted": True,
        "rule": {"kind": "label", "label": "sov", "equals": "y"}}).status_code == 201
    client.post("/v1/vigil/regions/discover", json={"values": [
        {"key": "gov-1", "labels": {"sov": "y"}}, "us-east-1"]})
    from boss_engine.db import begin

    with begin() as c:
        hidden = regions.list_regions(c, org, may_see_restricted=False)
        shown = regions.list_regions(c, org, may_see_restricted=True)
        assert [r["key"] for r in hidden] == ["us-east-1"]
        assert sorted(r["key"] for r in shown) == ["gov-1", "us-east-1"]
        # Only the discovery's own group for the day is visible; never the restricted one.
        assert [g["name"] for g in regions.list_groups(c, org, may_see_restricted=False)] == [
            regions.discovered_group_name()]
        sel = regions.resolve_selector(c, org, {"all": True, "include": ["gov-1"]},
                                       may_see_restricted=False)
        assert [r["key"] for r in sel["regions"]] == ["us-east-1"] and sel["unknown"] == ["gov-1"]
        assert regions.update_region(c, org, "gov-1", {"tier": 0},
                                     may_see_restricted=False) is None
        assert not regions.delete_region(c, org, "gov-1", may_see_restricted=False)
        assert regions.update_group(c, org, "Restricted", {"sort": 1},
                                    may_see_restricted=False) is None


# ── settings ────────────────────────────────────────────────────────────────────────────────

def test_settings_org_defaults_effective_merge_and_history(client, org, monkeypatch):
    from boss_engine.vigil import engines

    # What Codex lists on this host is the CLI's business; the test names it.
    monkeypatch.setattr(engines, "_offered",
                        lambda e: ("gpt-5-codex",) if e == "codex" else ())
    first = client.get("/v1/vigil/settings").json()
    assert first["org"]["version"] == 0 and first["effective"]["retention"]["default_days"] == 21
    saved = client.put("/v1/vigil/settings", json={"settings": {
        "retention": {"default_days": 14, "ceiling_days": 30},
        "root_cause": {"engine": "codex", "model": "gpt-5-codex"}}, "expected_version": 0})
    assert saved.status_code == 200, saved.text
    eff = saved.json()["effective"]
    assert eff["retention"] == {"default_days": 14, "ceiling_days": 30}
    assert eff["root_cause"]["engine"] == "codex" and eff["root_cause"]["max_per_run"] == 3
    wrong = client.put("/v1/vigil/settings", json={"settings": {
        "root_cause": {"engine": "codex", "model": "not-a-codex-model"}}})
    assert wrong.status_code == 422 and "codex lists" in wrong.text
    stale = client.put("/v1/vigil/settings", json={"settings": {}, "expected_version": 0})
    assert stale.status_code == 409
    bad = client.put("/v1/vigil/settings", json={"settings": {"retention": {"default_days": 60,
                                                                          "ceiling_days": 30}}})
    assert bad.status_code == 422 and "default_days" in bad.text
    assert client.put("/v1/vigil/settings", json={"settings": {"sensitivity": 6}}).status_code == 200
    hist = client.get("/v1/vigil/settings/history").json()["history"]
    assert [h["version"] for h in hist] == [2, 1] and hist[0]["settings"] == {"sensitivity": 6}
    from boss_engine.db import begin

    with begin() as c:
        # A task asks for less than the ceiling, never more; it cannot move the ceiling.
        assert settings_store.retention_days(c, org) == 21          # v2 dropped the override
        assert settings_store.retention_days(c, org, 7) == 7
        with pytest.raises(settings_store.SettingsError):
            settings_store.retention_days(c, org, 91)
        with pytest.raises(settings_store.SettingsError):
            settings_store.effective(c, org, {"retention": {"ceiling_days": 60}})


# ── runs, files, legal hold, retention ──────────────────────────────────────────────────────

def _run(engine, store, org, *, created=None, days=None, counts=None, files=None):
    with engine.begin() as c:
        folder = runs.open_run(c, store, org_id=org, project_id=PROJECT, task_id="vt_weekly",
                               period_start=P1[0], period_end=P1[1], retention_days=days,
                               version=next(_VERSIONS), now=created)
        for name, body in (files or {"findings.jsonl": b'{"id":"f1"}\n',
                                     "report/v1.html": b"<h1>Weekly</h1>"}).items():
            folder.put(name, body)
        runs.complete(c, folder, counts=counts or {"findings": 1, "problems": 0})
    return folder


def test_a_run_is_indexed_without_content_and_its_files_stream_through_the_api(
        client, engine, org, store):
    folder = _run(engine, store, org)
    rid = folder.manifest.run_id
    listed = client.get("/v1/vigil/runs").json()["runs"]
    assert [r["run_id"] for r in listed] == [rid]
    row = listed[0]
    assert row["status"] == "complete" and row["file_count"] == 2 and row["counts"] == {
        "findings": 1, "problems": 0}
    assert "store_uri" not in row and row["available"] and row["tombstone"] is None
    assert row["checksum"] == folder.manifest.checksum
    assert datetime.fromisoformat(row["expires_at"]) - datetime.fromisoformat(
        row["created_at"]) == timedelta(days=21)
    manifest = client.get(f"/v1/vigil/runs/{rid}/manifest").json()["manifest"]
    assert [f["path"] for f in manifest["files"]] == ["findings.jsonl", "report/v1.html"]
    got = client.get(f"/v1/vigil/runs/{rid}/files/report/v1.html")
    assert got.status_code == 200 and got.content == b"<h1>Weekly</h1>"
    assert got.headers["content-type"].startswith("text/html")
    assert got.headers["x-vigil-sha256"] == manifest["files"][1]["sha256"]
    assert "sandbox" in got.headers["content-security-policy"]
    assert got.headers["x-content-type-options"] == "nosniff"
    # (A literal report/../x is normalised by the HTTP client before it is sent.)
    for bad in ("nope.json", "manifest.json", "..%2F..%2Fetc%2Fpasswd", "report%2F..%2Fx.json",
                "%2Fetc%2Fpasswd"):
        assert client.get(f"/v1/vigil/runs/{rid}/files/{bad}").status_code in (404, 400), bad
    assert client.get("/v1/vigil/runs/vr_nope/manifest").status_code == 404
    # The index holds numbers only, the database refuses anything else.
    with engine.begin() as c, pytest.raises(Exception):
        c.execute(text("UPDATE vigil_runs SET counts = '{\"note\": \"eu-west-3 5xx\"}'::jsonb "
                       "WHERE run_id = :r"), {"r": rid})
    with pytest.raises(runs.RunError):
        runs.clean_counts({"findings": "nine"})


def test_the_database_has_no_content_column_on_the_run_index(engine):
    with engine.connect() as c:
        cols = dict(c.execute(text(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_name = 'vigil_runs' AND table_schema = current_schema()")).all())
    content = {n for n, t in cols.items() if t in ("text", "jsonb", "json", "bytea",
                                                    "character varying", "ARRAY")}
    assert content == {"run_id", "org_id", "project_id", "task_id", "status", "store_uri",
                       "checksum", "counts"}, content


def test_retention_deletes_expired_folders_audited_skips_held_ones_and_is_idempotent(
        client, engine, org, store, monkeypatch):
    old = NOW - timedelta(days=30)
    expired = _run(engine, store, org, created=old)
    held = _run(engine, store, org, created=old, files={"findings.jsonl": b"x"})
    gone = _run(engine, store, org, created=old, files={"health.json": b"{}"})
    fresh = _run(engine, store, org, days=7)
    store.delete_folder(gone.prefix)                       # someone already removed it
    hold = client.put(f"/v1/vigil/runs/{held.manifest.run_id}/legal-hold",
                      json={"on": True, "reason": "audit request 42"})
    assert hold.status_code == 200 and hold.json()["run"]["legal_hold"] is True

    out = retention.sweep(engine, get_settings())
    assert sorted(out["deleted"]) == sorted([expired.manifest.run_id, gone.manifest.run_id])
    assert out["already_gone"] == 1 and out["files"] == 3 and out["skipped"] == []
    assert store.list(expired.prefix) == [] and store.list(held.prefix) != []
    assert store.list(fresh.prefix) != []
    with engine.connect() as c:
        events = c.execute(text(
            "SELECT entity_id, data FROM events WHERE event_type = 'vigil.run.deleted'")).all()
        holds = c.execute(text(
            "SELECT count(*) FROM events WHERE event_type = 'vigil.legal_hold.set'")).scalar()
    assert holds == 1
    by_run = {e[0]: e[1] for e in events}
    audit = by_run[expired.manifest.run_id]
    # file_count is the manifest's data files; the folder also held manifest.json itself.
    assert audit["file_count"] == 2 and audit["files_deleted"] == 3
    assert audit["checksum"] == expired.manifest.checksum and audit["folder"].startswith(
        "vigil+local:")
    assert by_run[gone.manifest.run_id]["already_gone"] is True
    assert "Weekly" not in json.dumps(by_run)              # never content
    # The same deletion in the org's security audit log, which outlives the project.
    with engine.connect() as c:
        org_rows = c.execute(text(
            "SELECT target_id, details FROM identity_security_events WHERE org_id = :o "
            "AND event_type = 'vigil.run.deleted' AND target_id = ANY(:ids)"),
            {"o": org, "ids": [expired.manifest.run_id, gone.manifest.run_id]}).all()
    assert sorted(r[0] for r in org_rows) == sorted([expired.manifest.run_id,
                                                     gone.manifest.run_id])
    assert all(r[1]["reason"] == "retention" and r[1]["project_id"] == PROJECT for r in org_rows)
    # The tombstone: counts and period stay, files answer 410.
    row = client.get(f"/v1/vigil/runs/{expired.manifest.run_id}").json()["run"]
    assert row["status"] == "deleted" and row["tombstone"]["by"] == "retention"
    assert row["counts"] == {"findings": 1, "problems": 0}
    assert client.get(f"/v1/vigil/runs/{expired.manifest.run_id}/manifest").status_code == 410
    assert client.put(f"/v1/vigil/runs/{expired.manifest.run_id}/legal-hold",
                      json={"on": True}).status_code == 410
    # A second pass finds nothing; releasing the hold lets the next pass delete it.
    assert retention.sweep(engine, get_settings())["deleted"] == []
    released = client.put(f"/v1/vigil/runs/{held.manifest.run_id}/legal-hold", json={"on": False})
    assert released.status_code == 200
    assert retention.sweep(engine, get_settings())["deleted"] == [held.manifest.run_id]
    assert read_manifest(store, fresh.prefix).run_id == fresh.manifest.run_id


def test_a_folder_on_another_backend_is_skipped_never_marked_deleted(engine, org, store,
                                                                     monkeypatch):
    run = _run(engine, store, org, created=NOW - timedelta(days=30))
    monkeypatch.setattr(get_settings(), "vigil_store", "s3")
    monkeypatch.setattr(get_settings(), "s3_bucket", "boss-data")
    out = retention.sweep(engine, get_settings())
    assert out["deleted"] == [] and out["skipped"][0]["run_id"] == run.manifest.run_id
    with engine.connect() as c:
        assert c.execute(text("SELECT deleted_at FROM vigil_runs WHERE run_id = :r"),
                         {"r": run.manifest.run_id}).scalar() is None


def test_the_store_health_probe(client, store):
    out = client.get("/v1/vigil/store/health").json()
    assert out["ok"] is True and out["backend"] == "local"


# ── the Operations project ──────────────────────────────────────────────────────────────────

def test_the_operations_project_is_made_once_per_org_and_has_no_repository(client, engine, org):
    with engine.begin() as c:
        before = operations.find(c, org)
    made = client.post("/v1/vigil/operations-project")
    assert made.status_code == 200, made.text
    project = made.json()["project"]
    assert project["project_type"] == "operations" and project["name"] == "Operations"
    assert project["created"] is (before is None)
    again = client.post("/v1/vigil/operations-project").json()["project"]
    assert again["project_id"] == project["project_id"] and again["created"] is False
    with engine.connect() as c:
        repos = c.execute(text("SELECT count(*) FROM github_repository_bindings "
                               "WHERE project_id = :p"), {"p": project["project_id"]}).scalar()
        org_of = c.execute(text("SELECT w.org_id FROM projects p JOIN workspaces w "
                                "ON w.id = p.workspace_id WHERE p.id = :p"),
                           {"p": project["project_id"]}).scalar()
    assert repos == 0 and org_of == org
    # It is not a type anyone can ask for through POST /v1/projects.
    from boss_engine.bootstrap import project_type_for

    with pytest.raises(ValueError):
        project_type_for("operations")


def test_orphan_folders_past_the_ceiling_are_deleted_and_audited(engine, org, store):
    """A run whose transaction rolled back after its files were written leaves a folder with no
    index row: retention removes it once it is older than the 90-day ceiling plus the margin."""
    import os

    from boss_engine.vigil.store import join, run_prefix

    ancient = (NOW - timedelta(days=120)).timestamp()

    def age(prefix):
        for f in [*(store.root / prefix).rglob("*"), store.root / prefix]:
            os.utime(f, (ancient, ancient))

    orphan = run_prefix(org, "vt_weekly", "20260101T0000Z-20260108T0000Z", "vr_orphan_old")
    store.put(join(orphan, "findings.jsonl"), b"{}\n")
    store.put(join(orphan, "report/v1.html"), b"<p>x</p>")
    age(orphan)
    young = run_prefix(org, "vt_weekly", "20261201T0000Z-20261208T0000Z", "vr_orphan_young")
    store.put(join(young, "findings.jsonl"), b"{}\n")             # a run being written now
    # An old folder that still has a live index row (a held run) is never an orphan.
    held = _run(engine, store, org, created=NOW - timedelta(days=120))
    with engine.begin() as c:
        runs.set_legal_hold(c, held.manifest.run_id, org_id=org, on=True)
    age(held.prefix)

    out = retention.sweep(engine, get_settings())
    assert out["orphans"] == ["vr_orphan_old"] and out["deleted"] == []
    assert store.list(orphan) == [] and store.list(young) != [] and store.list(held.prefix) != []
    with engine.connect() as c:
        rows = c.execute(text(
            "SELECT details FROM identity_security_events WHERE org_id = :o "
            "AND event_type = 'vigil.run.deleted' AND target_id = 'vr_orphan_old'"),
            {"o": org}).scalars().all()
    assert len(rows) == 1 and rows[0]["reason"] == "orphan" and rows[0]["files_deleted"] == 2
    assert retention.sweep(engine, get_settings())["orphans"] == []      # idempotent


def test_a_region_has_a_timezone_rules_set_it_and_the_selector_returns_it(client, org):
    """Detection needs each region's local time for weekly seasonality and DST (#539 review)."""
    assert client.post("/v1/vigil/groups", json={
        "name": "EU", "tier": 2, "timezone": "Europe/Dublin",
        "rule": {"kind": "regex", "pattern": "^eu-"}}).status_code == 201
    assert client.post("/v1/vigil/groups", json={"name": "Bad", "timezone": "Mars/Base"}
                       ).status_code == 422
    made = client.post("/v1/vigil/regions", json={"key": "us-east-1"})
    assert made.json()["region"]["timezone"] == "UTC"
    assert client.post("/v1/vigil/regions", json={"key": "x-1", "timezone": "Nowhere/City"}
                       ).status_code == 422
    client.post("/v1/vigil/regions/discover", json={"values": ["eu-west-1", "eu-north-1"]})
    pinned = client.patch("/v1/vigil/regions/eu-north-1", json={"timezone": "Europe/Stockholm"})
    assert pinned.status_code == 200 and "timezone" in pinned.json()["region"]["manual_fields"]
    assert client.post("/v1/vigil/groups/apply-rules").status_code == 200
    zones = {r["key"]: r["timezone"] for r in client.get("/v1/vigil/regions").json()["regions"]}
    assert zones == {"us-east-1": "UTC", "eu-west-1": "Europe/Dublin",
                     "eu-north-1": "Europe/Stockholm"}
    sel = client.post("/v1/vigil/regions/resolve", json={"selector": {"all": True}}).json()
    assert {r["key"]: r["timezone"] for r in sel["regions"]} == zones
    # Changing the group's timezone moves its members on the next apply, never the pinned one.
    assert client.patch("/v1/vigil/groups/EU", json={"timezone": "Europe/London"}).status_code == 200
    client.post("/v1/vigil/groups/apply-rules")
    zones = {r["key"]: r["timezone"] for r in client.get("/v1/vigil/regions").json()["regions"]}
    assert zones["eu-west-1"] == "Europe/London" and zones["eu-north-1"] == "Europe/Stockholm"
