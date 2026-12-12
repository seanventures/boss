"""The workflows BOSS ships, and pointing a project at one.

A catalogue that does not validate is twelve workflows a customer can choose and never run. A
catalogue that re-seeds into a new version on every boot fills the version table with identical
rows and makes "which version is this run on" unanswerable. Both are cheap to get wrong and
expensive to notice, so they are pinned here.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import workflow_catalogue as catalogue
from boss_engine.services import workflows

TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test"
)


@pytest.fixture(scope="module")
def eng():
    engine = create_engine(TEST_DB, future=True)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT 1 FROM workflow_definitions LIMIT 1"))
    except Exception as error:                      # pragma: no cover
        pytest.skip(f"boss_test unavailable: {error}")
    with engine.begin() as c:
        for ddl in (
            "ALTER TABLE workflow_definitions ADD COLUMN IF NOT EXISTS namespace TEXT NOT NULL DEFAULT 'system'",
            "ALTER TABLE workflow_definitions ADD COLUMN IF NOT EXISTS is_catalogue BOOLEAN NOT NULL DEFAULT false",
            "ALTER TABLE workflow_definitions ADD COLUMN IF NOT EXISTS forked_from_version_id TEXT",
            *(f"ALTER TABLE workflow_definitions ADD COLUMN IF NOT EXISTS {column} TEXT"
              for column in ("standard_version_id", "standard_content_hash",
                             "standard_available_version_id", "standard_dismissed_version_id")),
        ):
            c.exec_driver_sql(ddl)
    return engine


@pytest.fixture()
def project(eng):
    pid = f"p_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        wid = c.execute(text("SELECT workspace_id FROM projects LIMIT 1")).scalar()
        if wid is None:
            pytest.skip("boss_test has no workspace")
        c.execute(
            text("INSERT INTO projects (id, workspace_id, name, slug) "
                 "VALUES (:i, :w, 'catalogue test', :s)"),
            {"i": pid, "w": wid, "s": pid},
        )
    yield pid
    with eng.begin() as c:
        # A seed into a project with no pack installs no role agent: every role-agent entry
        # `requires` the pack (or kinds) its agents work on, so only the workflow rows go.
        for table in ("workflow_mappings", "workflow_versions", "workflow_definitions",
                      "events", "receipts"):
            try:
                c.execute(text(f"DELETE FROM {table} WHERE project_id=:p"), {"p": pid})
            except Exception:
                pass
        c.execute(text("DELETE FROM projects WHERE id=:p"), {"p": pid})


# ── The catalogue itself ───────────────────────────────────────────────────────

def test_every_shipped_workflow_validates():
    """A catalogue entry that does not validate is a workflow a customer can pick and never
    run. They go through the same validator a customer's own workflow does."""
    for entry in catalogue.CATALOGUE:
        spec = {"entry_step": entry["steps"][0]["id"],
                "steps": [dict(s) for s in entry["steps"]]}
        workflows.validate_workflow_spec(spec)      # raises if wrong


def test_there_are_twelve_and_each_has_a_stable_key():
    keys = [e["key"] for e in catalogue.CATALOGUE]
    assert len(keys) == 28  # + onboard_config_file (R5), vigil_health_anomaly_report, vigil_demo_fleet
    assert len(set(keys)) == 28, "duplicate workflow key"
    for key in keys:
        assert key.replace("_", "").isalnum(), key


def test_each_declares_the_class_of_work_it_is_for():
    """Applying "Fast Fix" to every new project is a mistake worth preventing at the point of
    choosing, not after the first one ships without a spec."""
    for entry in catalogue.CATALOGUE:
        assert entry["work_class"] in catalogue.WORK_CLASSES, entry["key"]


def test_the_five_step_standard_path_is_present_and_in_order():
    """The workflow from the original request: research → meeting → build → deploy → monitor."""
    standard = next(e for e in catalogue.CATALOGUE if e["key"] == "standard_product_delivery")
    caps = [(s.get("binding") or {}).get("capability") for s in standard["steps"]]
    for earlier, later in (("research", "meeting"), ("meeting", "build"),
                           ("build", "deploy"), ("deploy", "monitor")):
        assert caps.index(earlier) < caps.index(later), f"{earlier} must precede {later}"


def test_anything_that_ships_to_production_is_gated():
    """Every workflow with a deploy step has a human gate on it. If this fails, some path
    through the catalogue puts software in production with nobody agreeing to it."""
    for entry in catalogue.CATALOGUE:
        caps = [(s.get("binding") or {}).get("capability") for s in entry["steps"]]
        if "deploy" not in caps:
            continue
        effective = workflows.validate_workflow_spec(
            {"entry_step": entry["steps"][0]["id"],
             "steps": [dict(s) for s in entry["steps"]]}
        )
        deploy = next(s for s in effective["steps"]
                      if (s.get("binding") or {}).get("capability") == "deploy")
        assert deploy["approval"]["mode"] == "manual", entry["key"]


def test_the_summary_counts_gates_from_the_effective_plan():
    """Counting from the raw entry reported "Minor Feature: 0 gates" for a workflow that stops
    at the door to production — the opposite of the truth, and the number a customer chooses on.
    """
    summary = {s["key"]: s for s in catalogue.catalogue_summary()}
    assert len(summary["minor_feature"]["gates"]) >= 1
    # REWRITTEN (2026-10-02). This asserted ">= 2" for Standard Product Delivery, which only
    # held by counting the PRD approval as a person's gate. That approval is answered by the
    # panel's own decision — automatically by default (boss-1: approved_by auto_approval twenty
    # seconds after the panel) — so the card promised a sign-off nobody gives. The release is
    # the person's gate; the PRD approval is listed apart, as automatic.
    standard = summary["standard_product_delivery"]
    assert "deploy" in standard["gates"]
    assert "spec_review" not in standard["gates"]
    assert "spec_review" in standard["automatic_approvals"]


def test_the_summary_says_what_a_project_must_already_have():
    summary = {s["key"]: s for s in catalogue.catalogue_summary()}
    assert "repository" in summary["standard_product_delivery"]["requires_project"]
    assert "deployment_target" in summary["standard_product_delivery"]["requires_project"]
    # A workflow that never builds needs neither.
    assert summary["research_led_discovery"]["requires_project"] == []


def test_a_grace_period_is_a_real_step_not_a_promise():
    """Deprecation removes something people depend on. The waiting is part of the workflow."""
    sunset = next(e for e in catalogue.CATALOGUE if e["key"] == "deprecation_sunset")
    timer = next(s for s in sunset["steps"] if s["kind"] == "timer")
    assert timer["wait_seconds"] >= 86_400


# ── Installing it ──────────────────────────────────────────────────────────────

def test_seeding_installs_every_workflow_as_a_product_standard(eng, project):
    with eng.begin() as c:
        result = catalogue.seed(c, project)
        rows = workflows.list_definitions(c, project, namespace="product")
        # An entry that needs a pack or a sample's connectors installs where they are, and is
        # skipped (with why) here.
        # A Marketplace pack's workflow is never seeded (workflow_marketplace): installed by choice.
        installable = [e for e in catalogue.CATALOGUE
                       if not catalogue._unmet(c, project, e) and not catalogue.in_pack(e["key"])]
    assert result["count"] == len(catalogue.CATALOGUE)
    assert len(rows) == len(installable)
    assert all(i.get("skipped") for i in result["installed"]
               if i["key"] not in {e["key"] for e in installable})
    for row in rows:
        assert row["namespace"] == "product"
        assert row["is_catalogue"] is True, f"{row['workflow_key']} is not a standard"
    # A project with no pack gets no role agent: none of them has anything to work on there.
    with eng.begin() as c:
        roles = c.execute(text("SELECT role_key FROM roles WHERE project_id=:p"),
                          {"p": project}).scalars().all()
    needed = {r for e in catalogue.CATALOGUE for r in catalogue.roles_needed(e)}
    assert not needed & set(roles), f"seeded into a pack-less project: {needed & set(roles)}"


def test_every_role_agent_entry_installs_only_where_its_pack_is():
    """A catalogue entry whose steps are role agents' judgement installs those agents with it
    (seed → install_roles). Ungated, it put them — and the workflow — into every project
    (rulebook_extraction's analyst did, 2026-11-01). Each one names what it works on."""
    for entry in catalogue.CATALOGUE:
        if catalogue.roles_needed(entry):
            requires = entry.get("requires") or {}
            assert (requires.get("ontology_pack") or requires.get("kinds")
                    or catalogue.ONTOLOGY_PACK_BY_ENTRY.get(entry["key"])), entry["key"]


def test_rulebook_extraction_needs_document_and_data_quality_kinds(eng, project):
    """It reads a document's clauses and writes data_quality_rule/dq_threshold nodes: one pack
    alone is not enough, both together install it (and its analyst)."""
    from boss_engine.services.knowledge import ontology_packs

    entry = next(e for e in catalogue.CATALOGUE if e["key"] == "rulebook_extraction")
    with eng.begin() as c:
        ontology_packs.set_project_pack(c, project_id=project, pack_id="banking-regulatory")
        assert "data_quality_rule" in (catalogue._unmet(c, project, entry) or "")
        ontology_packs.set_project_pack(c, project_id=project, pack_id="banking-dq")
        assert catalogue._unmet(c, project, entry) is None
        result = catalogue.seed_unlocked_by_pack(c, project, "banking-dq")
        assert "rulebook_extraction" in {i["key"] for i in result["installed"]
                                         if not i.get("skipped")}
        assert c.execute(text("SELECT 1 FROM roles WHERE project_id=:p AND "
                              "role_key='rulebook_analyst'"), {"p": project}).scalar()
        # This test's own rows: the packs and the roles the unlocked entries installed.
        for table in ("role_skills", "role_mcp_servers", "roles", "kg_ontology_packs"):
            try:
                with c.begin_nested():
                    c.execute(text(f"DELETE FROM {table} WHERE project_id=:p"), {"p": project})
            except Exception:
                pass
        ontology_packs._PROJECT_PACK_CACHE.pop(project, None)


def test_seeding_twice_does_not_create_a_second_copy(eng, project):
    """Called on every boot. Duplicate definitions would make "which workflow" ambiguous and
    duplicate versions would make "which version is this run on" unanswerable."""
    with eng.begin() as c:
        catalogue.seed(c, project)
        catalogue.seed(c, project)
        definitions = workflows.list_definitions(c, project, namespace="product")
        versions = c.execute(
            text("SELECT count(*) FROM workflow_versions WHERE project_id=:p"), {"p": project}
        ).scalar()
        n = sum(1 for e in catalogue.CATALOGUE
                if not catalogue._unmet(c, project, e) and not catalogue.in_pack(e["key"]))
    assert len(definitions) == n
    assert versions == n, f"re-seeding published {versions - n} redundant versions"


def test_a_seeded_workflow_is_edited_in_place_but_not_deleted(eng, project):
    """REWRITTEN (standards are editable in place, test_a_standard_is_edited_in_place): a
    seeded standard records its shipped version as its baseline, and stays undeletable."""
    with eng.begin() as c:
        catalogue.seed(c, project)
        row = next(r for r in workflows.list_definitions(c, project, namespace="product")
                   if r["workflow_key"] == "standard_product_delivery")
        assert row["modified"] is False
        baseline = c.execute(text("SELECT standard_version_id FROM workflow_definitions "
                                  "WHERE id = :i"), {"i": row["id"]}).scalar()
        assert baseline == row["active_version_id"]
        with pytest.raises(workflows.WorkflowNamespaceError):
            workflows.require_own(row, "deleted")


def test_seeding_does_not_touch_the_system_namespace(eng, project):
    with eng.begin() as c:
        catalogue.seed(c, project)
        system = workflows.list_definitions(c, project, namespace="system")
    assert system == []


# ── Applying one ───────────────────────────────────────────────────────────────

def test_applying_a_workflow_makes_it_resolve_for_that_class_of_work(eng, project):
    """The end of Phase 2: "new projects here use Standard Product Delivery", and the runtime
    resolves it the way it resolves everything else."""
    with eng.begin() as c:
        catalogue.seed(c, project)
        definition = next(r for r in workflows.list_definitions(c, project, namespace="product")
                          if r["workflow_key"] == "standard_product_delivery")
        version = c.execute(
            text("SELECT id FROM workflow_versions WHERE workflow_definition_id=:d "
                 "ORDER BY version DESC LIMIT 1"),
            {"d": definition["id"]},
        ).scalar()
        workflows.create_mapping(
            c, project_id=project, workflow_version_id=version,
            selector_kind="work_class", selector_value="project.new",
            scope_type="project", scope_id=project, priority=100, actor="test",
        )
        resolved = workflows.resolve_mapping(
            c, project_id=project, selector_kind="work_class", selector_value="project.new",
        )
    assert resolved["status"] == "selected"
    assert resolved["selected"]["workflow_version_id"] == version
    # It also says WHY that one won, which is what makes a surprising resolution debuggable.
    assert resolved["reason"]


def test_an_unmapped_class_of_work_resolves_to_nothing_rather_than_a_guess(eng, project):
    """Picking "some workflow" because none was chosen is how work silently follows a process
    nobody agreed to."""
    with eng.begin() as c:
        catalogue.seed(c, project)
        resolved = workflows.resolve_mapping(
            c, project_id=project, selector_kind="work_class", selector_value="bugfix",
        )
    # Reports "unmapped" with a reason rather than raising OR guessing. Seeding the catalogue
    # deliberately does not apply anything: installing twelve workflows is not the same as
    # choosing one, and a project that silently acquired a process nobody picked would be
    # worse than a project with none.
    assert resolved["status"] == "unmapped"
    assert resolved["selected"] is None
    assert "No approved workflow mapping" in resolved["reason"]


def test_the_list_the_console_reads_includes_declared_inputs(eng, project):
    """Start one decides whether to open the form from this field.

    The list query loaded input_schema and then dropped it, so every workflow looked like
    it declared nothing. The button sent a sample brief, and a workflow that needed a
    video link never asked for one.
    """
    schema = {
        "required": ["video_url"],
        "properties": {
            "video_url": {"type": "string", "format": "uri", "title": "Video link"},
        },
    }
    spec = {
        "entry_step": "hold",
        "input_schema": schema,
        "steps": [{"id": "hold", "kind": "timer", "wait_seconds": 1,
                   "binding": {}, "next": []}],
    }
    with eng.begin() as c:
        made = workflows.create_definition(
            c, project_id=project, workflow_key="needs_a_video", name="Needs a video",
            description=None, actor="test", namespace=workflows.PRODUCT_NAMESPACE,
        )
        workflows.publish_version(
            c, project_id=project, definition_id=made["id"], spec=spec, actor="test",
        )
        listed = {
            row["workflow_key"]: row
            for row in workflows.list_definitions(c, project, namespace="product")
        }
    assert listed["needs_a_video"]["input_schema"] == schema


# ── A standard added later reaches every project (dry run 3, gap #5) ───────────────────────

def test_a_standard_added_later_reaches_an_older_project(eng, project):
    """An older project lacked "Onboard a config file": the boot seed was the default project's
    only. seed_missing_everywhere installs just what a project never had."""
    with eng.begin() as c:
        catalogue.seed(c, project)
        c.execute(text("DELETE FROM workflow_definitions WHERE project_id=:p AND workflow_key="
                       "'onboard_config_file'"), {"p": project})
        assert "onboard_config_file" in catalogue.missing_keys(c, project)
        added = catalogue.seed_missing_everywhere(c, project_ids=[project])
        assert added == {project: ["onboard_config_file"]}
        assert catalogue.missing_keys(c, project) == frozenset()
        assert catalogue.seed_missing_everywhere(c, project_ids=[project]) == {}


def test_new_work_options_say_which_workflow_starts_from_a_file(eng, project):
    from boss_engine.services.project_experience import new_work

    with eng.begin() as c:
        catalogue.seed(c, project)
        opts = {o["key"]: o for o in new_work.options(c, project, "feature")}
    assert opts["onboard_config_file"]["starts_from_file"] is True
    assert opts["minor_feature"]["starts_from_file"] is False
