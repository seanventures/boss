"""THE OLD NORTHGATE GATEWAY WORKFLOW IS RETIRED, ITS HISTORY KEPT, ITS KEY FREED (BOSSAPP-1593).

"Northgate API Gateway Onboarding" (specpack/workflows/api_gateway_onboarding.yaml) was seeded
into every project and sat in Workflows beside "Onboard a config file", which replaced it; a
design partner had two onboarding workflows to choose from. And the Library's API partner
onboarding template installs under the same key, `api_gateway_onboarding`, so installing it in a
real project was refused ("This project already has a workflow …").

Now the file is marked `retired: true`: a new project is not given it, and in a project that has
it the boot pass retires it — out of the picker, its key renamed `api_gateway_onboarding__retired`,
its id and versions kept so every past run still reads — and the key is free for the template.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from sqlalchemy import text

from boss_engine.services import workflows

from .test_workflow_marketplace import _cleanup, _new_project, eng  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ROOT / "packages/specpack/workflows"
KEY = "api_gateway_onboarding"


@pytest.fixture()
def roots(tmp_path):
    """(before, after): the specpack as an earlier release shipped it, and as this one does."""
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    source = yaml.safe_load((SHIPPED / f"{KEY}.yaml").read_text())
    assert source["retired"] is True and source["id"] == KEY
    old = {k: v for k, v in source.items() if k not in ("retired", "retired_why")}
    (before / f"{KEY}.yaml").write_text(yaml.safe_dump(old))
    shutil.copy(SHIPPED / f"{KEY}.yaml", after / f"{KEY}.yaml")
    return before, after


def _row(c, pid, key):
    return c.execute(text("SELECT id, workflow_key, status, name FROM workflow_definitions "
                          "WHERE project_id = :p AND workflow_key = :k"),
                     {"p": pid, "k": key}).mappings().first()


def test_the_shipped_file_is_marked_retired_and_its_key_is_not_shipped():
    assert KEY in workflows.retired_specpack_keys(SHIPPED)
    assert KEY not in workflows.shipped_workflow_keys(SHIPPED)


def test_a_new_project_is_not_given_it(eng, roots):  # noqa: F811
    _, after = roots
    with eng.begin() as c:
        pid = _new_project(c, name="new project")
    try:
        with eng.begin() as c:
            seeded = workflows.seed_specpack_workflows(c, project_id=pid, workflow_root=after)
            assert KEY not in {r["workflow_key"] for r in seeded}
            assert _row(c, pid, KEY) is None
    finally:
        _cleanup(eng, [pid])


def test_a_project_that_has_it_keeps_its_history_and_frees_the_key(eng, roots):  # noqa: F811
    before, after = roots
    with eng.begin() as c:
        pid = _new_project(c, name="existing project")
    try:
        with eng.begin() as c:
            workflows.seed_specpack_workflows(c, project_id=pid, workflow_root=before)
            old = _row(c, pid, KEY)
            assert old is not None and old["status"] == "active"
            versions = c.execute(text("SELECT count(*) FROM workflow_versions WHERE "
                                      "workflow_definition_id = :d"), {"d": old["id"]}).scalar()
        with eng.begin() as c:
            assert workflows.retire_specpack_workflows(c, pid, after) == [KEY]
            assert _row(c, pid, KEY) is None
            kept = _row(c, pid, KEY + workflows.RETIRED_KEY_SUFFIX)
            assert kept["id"] == old["id"] and kept["status"] == "retired"
            assert kept["name"] == old["name"]
            assert c.execute(text("SELECT count(*) FROM workflow_versions WHERE "
                                  "workflow_definition_id = :d"), {"d": old["id"]}).scalar() == versions
            event = c.execute(text("SELECT data FROM events WHERE project_id = :p AND "
                                   "event_type = 'workflow.definition_retired' AND entity_id = :d"),
                              {"p": pid, "d": old["id"]}).scalar()
            assert event["renamed_to"] == KEY + "__retired" and "Onboard a config file" in event["why"]
            # Idempotent, and the boot pass does the same for every project.
            assert workflows.retire_specpack_workflows(c, pid, after) == []
            # THE KEY IS FREE: the Library's template installs under it.
            made = workflows.create_definition(c, project_id=pid, workflow_key=KEY,
                                               name="API gateway onboarding", description=None, actor="ceo",
                                               namespace=workflows.PRODUCT_NAMESPACE)
            assert made["workflow_key"] == KEY
    finally:
        _cleanup(eng, [pid])


def test_a_run_still_going_keeps_it_until_the_next_pass(eng, roots):  # noqa: F811
    before, after = roots
    with eng.begin() as c:
        pid = _new_project(c, name="busy project")
    try:
        with eng.begin() as c:
            workflows.seed_specpack_workflows(c, project_id=pid, workflow_root=before)
            old = _row(c, pid, KEY)
            version = c.execute(text("SELECT id FROM workflow_versions WHERE "
                                     "workflow_definition_id = :d LIMIT 1"), {"d": old["id"]}).scalar()
            c.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                           "workflow_version_id, actor, status) VALUES (:i, :p, :d, :v, 'ceo', "
                           "'running')"),
                      {"i": f"wfr_busy_{pid}", "p": pid, "d": old["id"], "v": version})
        with eng.begin() as c:
            assert workflows.retire_specpack_workflows(c, pid, after) == []
            assert _row(c, pid, KEY)["status"] == "active"
            c.execute(text("UPDATE workflow_runs SET status = 'completed' WHERE id = :i"),
                      {"i": f"wfr_busy_{pid}"})
        with eng.begin() as c:
            assert workflows.retire_specpack_workflows(c, pid, after) == [KEY]
            assert workflows.retire_specpack_workflows(c, pid, after) == []      # a no-op after
            kept = _row(c, pid, KEY + workflows.RETIRED_KEY_SUFFIX)
            assert c.execute(text("SELECT count(*) FROM workflow_runs WHERE "
                                  "workflow_definition_id = :d"), {"d": kept["id"]}).scalar() == 1
    finally:
        _cleanup(eng, [pid])


def test_the_retired_workflow_stays_boss_s_own():
    """Its history is protected like any shipped workflow's: an operator surface cannot publish
    over it under its key or its retired key; a team's own copy (product namespace) is theirs."""
    for key in (KEY, KEY + workflows.RETIRED_KEY_SUFFIX):
        with pytest.raises(workflows.WorkflowNamespaceError):
            workflows.refuse_operator_edit_of_boss_workflow(
                {"workflow_key": key, "namespace": workflows.SYSTEM_NAMESPACE}, SHIPPED)
    workflows.refuse_operator_edit_of_boss_workflow(
        {"workflow_key": KEY, "namespace": workflows.PRODUCT_NAMESPACE}, SHIPPED)
