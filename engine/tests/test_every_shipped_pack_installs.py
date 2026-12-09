"""EVERY PACK BOSS SHIPS IS IN THE LIBRARY AND INSTALLS ON AN EMPTY PROJECT (BOSSAPP-1589/1590).

    "what happened to those custom/ marketplace workflows that we wanted to ship as part of the
     package and people can install the samples ... all those banking use case we added, I dont
     see anything available in the workflow library"

The Library offered three BOSS packs; the regulatory, AML and rulebook workflows were invisible
until a Knowledge Graph action, the fifteen examples were scripts outside the image, and the
Northgate onboarding rules shipped in a pack directory nothing read. Pinned here, on a fresh
project, the way an install meets them:

  * the Library lists EVERY entry of SHIPPED_PACKS, each with its state (ready / needs), icon,
    samples and — for API partner onboarding — the 20 rules read from its pack directory;
  * each pack installs cleanly (a locked one with its sample, one action), and lists as added;
  * the confirm's preview writes nothing; "Use my connectors" adds a locked pack as Waiting;
  * Undo removes only what that Add made; a name clash is kept both or replaced;
  * the specpack loader reads pack directories; the everyday pack is the examples, current;
  * the org's "BOSS samples" switch is on by default.
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import workflow_catalogue as catalogue
from boss_engine.services import workflow_marketplace as market
from boss_engine.services import workflows

TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test")
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def eng():
    engine = create_engine(TEST_DB, future=True)
    # THE SCHEMA, APPLIED HERE: on a fresh test database this file runs (it never skips because
    # another suite has not created the tables yet).
    from boss_engine.config import get_settings
    from boss_engine.db import ensure_schema

    ensure_schema(engine, get_settings())
    with engine.begin() as c:
        c.execute(text("SELECT 1 FROM workflow_definitions LIMIT 1"))
    return engine


@pytest.fixture(scope="module")
def workspace(eng):
    """An org of its own: what these tests install never shows in another test's org-wide
    "installed in" (the Library lists where a pack is across the org)."""
    tag = uuid.uuid4().hex[:8]
    with eng.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, :o)"), {"o": f"org_pk{tag}"})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, :w)"),
                  {"w": f"ws_pk{tag}", "o": f"org_pk{tag}"})
    return f"ws_pk{tag}"


@pytest.fixture()
def project(eng, workspace):
    """A fresh project as Add a project makes one: the standards seeded, nothing else."""
    pid = f"p_pk_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, 'Pack test', :i)"), {"i": pid, "w": workspace})
        catalogue.seed(c, pid)
    yield pid
    # GONE AFTERWARDS, through the product's own project delete: other suites pick "the first
    # project's workspace" and must never meet these packs.
    from boss_engine.config import get_settings
    from boss_engine.services import projects_delete

    try:
        with eng.begin() as c:
            projects_delete.purge(c, get_settings(), pid, actor="test")
    except Exception:  # noqa: BLE001 — best effort; the org is this module's own
        pass


def _keys(c, project) -> set[str]:
    return {str(k) for k in c.execute(
        text("SELECT workflow_key FROM workflow_definitions WHERE project_id = :p "
             "AND status <> 'retired'"), {"p": project}).scalars()}


def _listed(c, project) -> dict:
    return {p["id"]: p for p in market.list_packs(c, project)}


def test_the_library_lists_every_shipped_pack_with_its_state(eng, project):
    with eng.begin() as c:
        listed = _listed(c, project)
    assert set(market.SHIPPED_PACKS) <= set(listed)
    for pack_id, pack in market.SHIPPED_PACKS.items():
        item = listed[pack_id]
        assert item["source"] == "boss" and item["workflows"], pack_id
        assert item["state"] in ("ready", "needs"), (pack_id, item["state"])
        assert item["icon"] == pack.icon
    # The banking packs are there, locked ones saying how to unlock them.
    assert listed["banking-aml"]["state"] == "needs"
    assert [s["key"] for s in listed["banking-aml"]["samples"]] == ["aml"]
    assert any(not n["ok"] and n["fix"] == {"kind": "sample", "keys": ["aml"]}
               for n in listed["banking-aml"]["needs"])
    assert listed["banking-dq"]["state"] == "needs"
    # A document they run on is not in the Knowledge Graph: locked, not a plain Add (walk L-2).
    assert listed["banking-regulatory"]["state"] == "needs"
    assert listed["rulebook-extraction"]["state"] == "needs"
    # API partner onboarding carries the Northgate onboarding rules from its pack directory.
    rules = listed["api-gateway-onboarding"]["rules"]
    assert rules["count"] == 20 and rules["schema"] is True
    assert {"validator", "autofixer"} <= set(rules["includes"])
    # The everyday pack is the fifteen examples, as one pack.
    assert len(listed["everyday-team-workflows"]["workflows"]) == 15


@pytest.mark.parametrize("pack_id", sorted(market.SHIPPED_PACKS))
def test_each_shipped_pack_installs_cleanly_on_an_empty_project(eng, project, pack_id):
    pack = market.SHIPPED_PACKS[pack_id]
    with eng.begin() as c:
        result = market.add_pack(c, project, pack_id, "ceo", with_samples=pack.samples)
    assert result["pack_id"] == pack_id and result["installed"]
    with eng.begin() as c:
        have = _keys(c, project)
        item = _listed(c, project)[pack_id]
    for wf in item["workflows"]:
        assert wf["key"] in have, (pack_id, wf["key"])
    # Added — or Waiting where a workflow calls something an empty install cannot have (the
    # everyday pack's email); never refused, never half-written.
    assert item["state"] in ("added", "waiting"), (pack_id, item["state"])
    if pack.samples or pack.standard_keys:
        assert item["state"] == "added", item
    assert item["installed"] is True


def test_the_preview_writes_nothing_and_says_what_it_adds(eng, project):
    with eng.begin() as c:
        before = _keys(c, project)
        seen = market.preview(c, project, "api-gateway-onboarding")
        aml = market.preview(c, project, "banking-aml")
        everyday = market.preview(c, project, "everyday-team-workflows")
        assert _keys(c, project) == before
    assert seen["dry_run"] is True and seen["state"] == "ready"
    (wf,) = seen["adds"]["workflows"]
    assert wf["key"] == "api_gateway_onboarding" and wf["new"] is True and wf["steps"]
    assert all(set(s) == {"title", "person"} for s in wf["steps"])
    assert seen["adds"]["rules"]["count"] == 20
    assert aml["state"] == "needs" and aml["samples"][0]["key"] == "aml"
    assert {a["key"] for a in aml["adds"]["agents"]}
    assert [p["pack_id"] for p in aml["adds"]["ontology_packs"]] == ["banking-aml"]
    assert len(everyday["adds"]["workflows"]) == 15 and everyday["adds"]["skills"]
    # C4: the confirm names the project it adds to, by name (never only its id).
    assert seen["project"]["id"] == project and seen["project"]["name"]
    # A5/C5: each card knows the sample project it sets up (Sample.pack), and only those do.
    with eng.begin() as c:
        listed = _listed(c, project)
    assert listed["api-gateway-onboarding"]["sample_project"] == "api-partner-onboarding"
    assert listed["banking-aml"]["sample_project"] == "aml"
    assert listed["banking-dq"]["sample_project"] == "data-quality"
    assert listed["sre-helpdesk"]["sample_project"] is None


def test_use_my_connectors_adds_a_locked_pack_as_waiting_and_undo_takes_it_back(eng, project):
    from boss_engine.services.knowledge.ontology_packs import has_pack

    with eng.begin() as c:
        result = market.add_pack(c, project, "banking-aml", "ceo")
    assert result["state"] == "waiting"
    assert result["created"]["ontology_packs"] == ["banking-aml"]
    (row,) = result["installed"]
    assert row["waiting"] and "connector" in row["waiting"]
    with eng.begin() as c:
        item = _listed(c, project)["banking-aml"]
        assert item["state"] == "waiting"
        market.undo(c, project, "banking-aml", result["add_id"], "ceo")
        assert not has_pack(c, project_id=project, pack_id="banking-aml")
        assert _listed(c, project)["banking-aml"]["state"] == "needs"


def test_undo_removes_only_what_that_add_made(eng, project):
    with eng.begin() as c:
        before = _keys(c, project)
        result = market.add_pack(c, project, "sre-helpdesk", "ceo")
        assert result["created"]["definitions"]
        assert "incident_response" in _keys(c, project)
        # UNDO TAKES ONLY THE SERVER'S RECORD OF THE ADD: an id it never made is not found, and
        # another pack's Add is refused.
        with pytest.raises(market.MarketplaceNotFound):
            market.undo(c, project, "sre-helpdesk", "padd_not_an_add", "ceo")
        with pytest.raises(market.MarketplaceError):
            market.undo(c, project, "banking-dq", result["add_id"], "ceo")
        out = market.undo(c, project, "sre-helpdesk", result["add_id"], "ceo")
        assert [r["key"] for r in out["removed"]] == ["incident_response"]
        assert _keys(c, project) == before
        with pytest.raises(market.MarketplaceError):
            market.undo(c, project, "sre-helpdesk", result["add_id"], "ceo")   # once only


def test_a_name_clash_is_refused_kept_both_or_replaced(eng, project):
    with eng.begin() as c:
        mine = workflows.create_definition(
            c, project_id=project, workflow_key="incident_response", name="Our incidents",
            description="", actor="ceo", namespace=workflows.PRODUCT_NAMESPACE)
        seen = market.preview(c, project, "sre-helpdesk")
        assert [x["key"] for x in seen["clash"]] == ["incident_response"]
        with pytest.raises(market.MarketplaceError):
            market.install(c, project, "sre-helpdesk", "ceo")
        kept = market.add_pack(c, project, "sre-helpdesk", "ceo", on_clash="keep_both")
        assert [r["key"] for r in kept["installed"]] == ["incident_response_2"]
        assert {"incident_response", "incident_response_2"} <= _keys(c, project)
        market.undo(c, project, "sre-helpdesk", kept["add_id"], "ceo")
        replaced = market.add_pack(c, project, "sre-helpdesk", "ceo", on_clash="replace")
        assert [r["key"] for r in replaced["installed"]] == ["incident_response"]
        row = c.execute(text("SELECT marketplace_pack_id FROM workflow_definitions "
                             "WHERE id = :d"), {"d": replaced["installed"][0]["definition_id"]}
                        ).scalar()
        assert row == "sre-helpdesk"
        # YOURS IS RETIRED, NOT DELETED, and Undo puts it back under its own key.
        aside = c.execute(text("SELECT workflow_key, status FROM workflow_definitions WHERE id = :d"),
                          {"d": mine["id"]}).mappings().one()
        assert aside["status"] == "retired" and aside["workflow_key"].startswith("incident_response_replaced")
        out = market.undo(c, project, "sre-helpdesk", replaced["add_id"], "ceo")
        assert out["restored"] == ["incident_response"]
        back = c.execute(text("SELECT workflow_key, status FROM workflow_definitions WHERE id = :d"),
                         {"d": mine["id"]}).mappings().one()
        assert (back["workflow_key"], back["status"]) == ("incident_response", "active")


def test_the_boss_samples_switch_is_on_by_default_and_turns_off(eng, project):
    from boss_engine.services import project_settings as ps

    with eng.begin() as c:
        assert market.samples_enabled(c, project) is True
        ps.set_one(c, project, "boss_samples", "off", actor="ceo", scope="project")
        assert market.samples_enabled(c, project) is False


def test_the_specpack_loader_reads_pack_directories():
    from boss_engine.config import get_settings
    from boss_engine.services.specpack import SpecPackService

    service = SpecPackService(get_settings())
    ids = {p["pack_id"] for p in service.list_available_packs()}
    assert "api_gateway_onboarding" in ids and "core_v1" in ids
    spec = service.load_pack_spec("api_gateway_onboarding")
    assert spec["artifacts"]["rulebook"] == "rules/api-guidelines.yaml"
    assert service._pack_path("core_v1").name == "core_v1.yaml"


def test_the_everyday_pack_is_the_examples_as_they_are_now():
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "examples_to_pack.py"),
                           "--check"], capture_output=True, text=True, cwd=ROOT)
    assert done.returncode == 0, done.stdout + done.stderr


def test_undo_after_a_sample_load_takes_back_the_workflow_the_sample_seeded(eng, project):
    with eng.begin() as c:
        result = market.add_pack(c, project, "banking-aml", "ceo", with_samples=("aml",))
        assert result["state"] == "added" and result["created"]["definitions"]
        market.undo(c, project, "banking-aml", result["add_id"], "ceo")
        assert "aml_alert_investigation" not in _keys(c, project)


def _enabled(c, project) -> set[str]:
    return {str(k) for k in c.execute(text(
        "SELECT skill_id FROM project_skills WHERE project_id = :p AND enabled"),
        {"p": project}).scalars()}


def test_an_add_without_owner_rights_turns_nothing_on_and_waits(eng, project):
    with eng.begin() as c:
        before = _enabled(c, project)
        needs = market.privileged_needs(c, project, "everyday-team-workflows")
        assert needs, "the everyday pack turns skills on"
        seen = market.preview(c, project, "everyday-team-workflows", may_enable=False)
        assert any(k["owner"] for k in seen["adds"]["skills"])
        result = market.add_pack(c, project, "everyday-team-workflows", "operator",
                                 may_enable=False)
        assert _enabled(c, project) == before, "an Add without skill:manage enabled skills"
        assert result["owner_needs"] and result["state"] == "waiting"
        waiting = [r for r in result["installed"] if r.get("waiting")]
        assert waiting and all("Needs an Owner" in r["waiting"] for r in waiting if r.get("owner"))
        # A sync never turns them on either.
        market.sync_shipped(c, project_ids=[project])
        assert _enabled(c, project) == before
        assert _listed(c, project)["everyday-team-workflows"]["state"] == "waiting"


def test_the_boot_sync_never_turns_a_skill_back_on_nor_recreates_a_step(eng, project):
    from boss_engine.services.skill_registry import disable_skill

    with eng.begin() as c:
        before = _enabled(c, project)
        market.add_pack(c, project, "everyday-team-workflows", "ceo")
        turned_on = sorted(_enabled(c, project) - before)    # what this Add turned on
        assert turned_on
        for skill in turned_on:
            disable_skill(c, project, skill, "owner")
        label = "Read the meeting"
        c.execute(text("DELETE FROM workflow_custom_steps WHERE project_id = :p AND label = :l"),
                  {"p": project, "l": label})
        market.sync_shipped(c, project_ids=[project])
        market.publish_waiting(c, project)
        assert not (set(turned_on) & _enabled(c, project)), "a sync turned an Owner's 'off' back on"
        assert not c.execute(text("SELECT 1 FROM workflow_custom_steps WHERE project_id = :p "
                                  "AND label = :l"), {"p": project, "l": label}).first()


def test_the_samples_switch_reads_off_however_it_is_written():
    for word in ("off", "OFF", "false", "0", "no", " No "):
        assert market.parse_switch(word) is False, word
    for word in ("on", "true", "1", "yes", None, ""):
        assert market.parse_switch(word) is True, word


def test_a_pack_whose_document_is_missing_is_locked_until_the_graph_holds_one(eng, project):
    """UI walk L-2: the server listed Regulatory and Rulebook as "ready" while their own needs
    said "not set up", so the card offered a plain Add. An unmet need is a lock, said by the
    server; the card's one action opens Knowledge Graph › Documents. A document there unlocks."""
    with eng.begin() as c:
        listed = _listed(c, project)
    for pack_id, key in (("banking-regulatory", "knowledge:regulation"),
                         ("rulebook-extraction", "knowledge:rulebook")):
        item = listed[pack_id]
        need = next(n for n in item["needs"] if n["key"] == key)
        assert need["ok"] is False and not need.get("optional"), pack_id
        assert need["fix"]["kind"] == "knowledge" and need["fix"]["tab"] == "documents"
        assert need["fix"]["label"] and "Knowledge Graph" in need["detail"]
        assert item["state"] == "needs", pack_id
    assert listed["rulebook-extraction"]["needs"][-1]["fix"]["label"] == "Load sample"

    from boss_engine.services.knowledge import documents
    from boss_engine.services.knowledge.ontology_packs import set_project_pack

    with eng.begin() as c:
        set_project_pack(c, project_id=project, pack_id="banking-regulatory", set_by="ceo")
        documents.add_document(c, project_id=project, title="A regulation", source_url="",
                               citation="Reg 1", clauses=[{"section": "1", "text": "Keep records."}])
    with eng.begin() as c:
        item = _listed(c, project)["banking-regulatory"]
    need = next(n for n in item["needs"] if n["key"] == "knowledge:regulation")
    assert need["ok"] is True and need["fix"] is None
    assert item["state"] != "needs"


def _own(c, project, key="incident_response", *, catalogue_row=False, namespace=None):
    d = workflows.create_definition(
        c, project_id=project, workflow_key=key, name="Our incidents", description="",
        actor="ceo", namespace=namespace or workflows.PRODUCT_NAMESPACE, is_catalogue=catalogue_row)
    if namespace and namespace != workflows.PRODUCT_NAMESPACE:
        return d, None
    version = workflows.publish_version(
        c, project_id=project, definition_id=d["id"], actor="ceo",
        spec={"entry_step": "tell", "steps": [{"id": "tell", "kind": "capability", "next": [],
              "binding": {"capability": "notify", "inputs": {"message": "x"}}}]})
    return d, version


def test_replace_never_touches_a_standard_or_a_boss_workflow(eng, project):
    with eng.begin() as c:
        _own(c, project, catalogue_row=True)
        seen = market.preview(c, project, "sre-helpdesk")
        assert seen["clash"][0]["replaceable"] is False
        with pytest.raises(market.MarketplaceError):
            market.add_pack(c, project, "sre-helpdesk", "ceo", on_clash="replace")
        kept = market.add_pack(c, project, "sre-helpdesk", "ceo", on_clash="keep_both")
        assert [r["key"] for r in kept["installed"]] == ["incident_response_2"]


def test_replace_never_touches_an_internal_namespace_workflow(eng, project):
    with eng.begin() as c:
        c.execute(text("DELETE FROM workflow_definitions WHERE project_id = :p "
                       "AND workflow_key = 'incident_response'"), {"p": project})
        _own(c, project, namespace="system")
        assert market.preview(c, project, "sre-helpdesk")["clash"][0]["replaceable"] is False
        with pytest.raises(market.MarketplaceError):
            market.add_pack(c, project, "sre-helpdesk", "ceo", on_clash="replace")


def test_replace_waits_for_a_live_run_and_drops_the_old_mappings(eng, project):
    with eng.begin() as c:
        mine, version = _own(c, project)
        run_id = f"wr_{uuid.uuid4().hex[:10]}"
        c.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                       "workflow_version_id, actor, status) VALUES (:id, :p, :d, :v, 'ceo', 'running')"),
                  {"id": run_id, "p": project, "d": mine["id"], "v": version["id"]})
        c.execute(text("INSERT INTO workflow_mappings (id, project_id, workflow_version_id, "
                       "selector_kind, selector_value, scope_type, scope_id, created_by) VALUES "
                       "(:id, :p, :v, 'work_class', 'incident', 'project', :p, 'ceo')"),
                  {"id": f"wm_{uuid.uuid4().hex[:10]}", "p": project, "v": version["id"]})
        with pytest.raises(market.MarketplaceError):
            market.add_pack(c, project, "sre-helpdesk", "ceo", on_clash="replace")
        c.execute(text("UPDATE workflow_runs SET status = 'completed' WHERE id = :id"), {"id": run_id})
        market.add_pack(c, project, "sre-helpdesk", "ceo", on_clash="replace")
        assert not c.execute(text("SELECT 1 FROM workflow_mappings WHERE workflow_version_id = :v"),
                             {"v": version["id"]}).first()
