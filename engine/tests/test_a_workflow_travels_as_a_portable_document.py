"""A WORKFLOW TRAVELS AS A PORTABLE DOCUMENT (G2, services/workflow_io.py).

One real database stands for two installs: a configured source project and a clean target.
The source workflow — a custom MCP step with a manual approval, a decision gate, a named
captain and a server whose token lives in the vault — is exported as a boss-workflow.v1
document and the claims pinned here are:

* the document carries the vault REF NAME and never the secret's value (and the class-wide
  secret-shape guard refuses any document that still carries one);
* a preview on a clean target reports every gap — unknown role keys, missing skills, missing
  MCP servers, servers granted to nobody, secrets to provide — and writes NOTHING;
* an import into a ready target round-trips: the re-export is the same document (sources and
  vault ref names aside, which are each install's own);
* importing the same document twice yields ONE workflow, unchanged: same definition, same
  version, no second row;
* a document whose content was edited fails its checksum and is refused;
* the export/import tools ride the engine tool registry, which is what the MCP server lists.
"""
from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.config import get_settings
from boss_engine.services import (agents, mcp_registry, skill_definitions,
                                  workflow_custom_steps, workflow_io, workflows)
from boss_engine.services.specpack import SpecPackService

TEST_DB = os.environ.get(
    "BOSS_TEST_DATABASE_URL", "postgresql+psycopg://boss:boss@localhost:5432/boss_test"
)

SECRET = "sk-workflow-io-NEVER-LEAVES-7b2d91"
ACTOR = "op"


@pytest.fixture(scope="module")
def eng():
    engine = create_engine(TEST_DB, future=True)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT 1 FROM workflow_definitions LIMIT 1"))
    except Exception as error:  # pragma: no cover
        pytest.skip(f"boss_test unavailable: {error}")
    yield engine
    engine.dispose()


def _new_project(eng, prefix: str) -> str:
    pid = f"{prefix}_{uuid.uuid4().hex[:10]}"
    with eng.begin() as c:
        wid = c.execute(text("SELECT workspace_id FROM projects LIMIT 1")).scalar()
        if wid is None:
            pytest.skip("boss_test has no workspace")
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:i, :w, :i, :i)"), {"i": pid, "w": wid})
    return pid


def _drop_project(eng, pid: str) -> None:
    with eng.begin() as c:
        c.execute(text("DELETE FROM secret_material WHERE ref_key IN "
                       "(SELECT ref_key FROM secret_refs WHERE project_id = :p)"), {"p": pid})
        for table in ("workflow_versions", "workflow_definitions", "workflow_custom_steps",
                      "role_mcp_servers", "role_skills", "skill_definitions", "mcp_servers",
                      "secret_refs", "roles", "decisions", "events", "receipts"):
            try:
                with c.begin_nested():
                    c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": pid})
            except Exception:  # noqa: BLE001 — best-effort hygiene on a shared test database
                pass
        try:
            with c.begin_nested():
                c.execute(text("DELETE FROM projects WHERE id = :p"), {"p": pid})
        except Exception:  # noqa: BLE001
            pass


def _equip(eng, pid: str, *, secret: str) -> None:
    """Configure a project the way the source was configured, through BOSS's own services."""
    settings = get_settings()
    with eng.begin() as c:
        SpecPackService(settings).register_role(
            c, pid, "builder", display_name="Builder", autonomy_level=1,
            spec={"purpose": "builds"}, actor=ACTOR)
        skill_definitions.save_skill(
            c, project_id=pid, actor=ACTOR, skill_key="house_style", label="House style",
            behaviour_kind="guide", summary="How we write", knowledge="Short sentences.",
            mode="create")
        mcp_registry.register_mcp_server(
            c, pid, "docs", "https://docs.example.invalid/mcp", actor=ACTOR,
            settings=settings, risk_tier=1, description="Docs search",
            auth={"type": "bearer", "secret": secret})
        server = mcp_registry.find_mcp_server(c, pid, "docs")
        agents.grant_mcp(c, pid, actor=ACTOR, role_key="builder",
                         mcp_server_id=server["id"], tools=["search"])
        skill_definitions.assign_skill_to_role(c, project_id=pid, actor=ACTOR,
                                               role_key="builder", skill_id="house_style")


SPEC = {
    "entry_step": "gather",
    "steps": [
        {"id": "gather", "kind": "capability", "binding": {"custom_step": "search_docs"},
         "captain": "builder", "approval": {"mode": "manual"},
         "question": "Run the docs search?", "next": ["gate"]},
        {"id": "gate", "kind": "decision", "question": "Ship it?", "captain": "human",
         "binding": {}, "next": ["hold"]},
        {"id": "hold", "kind": "timer", "wait_seconds": 5, "binding": {}, "next": []},
    ],
}


def _publish_source(eng, pid: str) -> None:
    with eng.begin() as c:
        server = mcp_registry.find_mcp_server(c, pid, "docs")
        workflow_custom_steps.create(
            c, project_id=pid, label="Search docs", binding_kind="mcp_tool", actor=ACTOR,
            mcp_server_id=server["id"], mcp_tool_name="search", step_key="search_docs")
        made = workflows.create_definition(
            c, project_id=pid, workflow_key="docs_review", name="Docs review",
            description="search then gate", actor=ACTOR,
            namespace=workflows.PRODUCT_NAMESPACE)
        workflows.publish_version(c, project_id=pid, definition_id=made["id"],
                                  spec=SPEC, actor=ACTOR)


@pytest.fixture(scope="module")
def installs(eng):
    src, dst, clean = (_new_project(eng, "p_wfio_src"), _new_project(eng, "p_wfio_dst"),
                       _new_project(eng, "p_wfio_clean"))
    _equip(eng, src, secret=SECRET)
    _publish_source(eng, src)
    _equip(eng, dst, secret="sk-the-targets-own-token-55aa")
    yield src, dst, clean
    for pid in (src, dst, clean):
        _drop_project(eng, pid)


@pytest.fixture(scope="module")
def document(eng, installs):
    src, _, _ = installs
    with eng.begin() as c:
        return workflow_io.export_workflow(c, project_id=src, workflow_key="docs_review",
                                           actor=ACTOR)


# --------------------------------------------------------------------------- #
# Secrets travel as vault ref names, never values
# --------------------------------------------------------------------------- #

def test_the_export_carries_the_vault_ref_name_and_never_the_secret(eng, installs, document):
    src, _, _ = installs
    dumped = json.dumps(document)
    assert SECRET not in dumped and SECRET[-6:] not in dumped
    (secret,) = document["requires"]["secrets"]
    assert secret["value"] is None and secret["placeholder"] is True
    assert secret["server"] == "docs" and secret["kind"] == "api_token"
    with eng.begin() as c:
        row = c.execute(text("SELECT id, ref_key FROM secret_refs WHERE project_id = :p"),
                        {"p": src}).mappings().first()
    # The vault ref NAME is the one representation; the install's internal ref id never travels.
    assert secret["vault_ref"] == row["ref_key"]
    assert row["id"] not in dumped


def test_a_document_carrying_a_secret_shaped_value_is_refused_as_a_class():
    """One guard for everything that leaves an install: the same secret-shape rule project
    portability enforces refuses this format too, whatever key the value hides under."""
    for key in ("api_key", "client_secret", "password", "bearer_token"):
        with pytest.raises(workflow_io.WorkflowIOError, match="secret-shaped"):
            workflow_io.assert_no_secret_values(
                {"workflow": {"spec": {"steps": [{"binding": {key: "sk-live-value"}}]}}})


def test_every_export_passes_through_the_secret_guard(eng, installs, monkeypatch):
    """The guard is wired into export itself, not only available beside it."""
    src, _, _ = installs
    called = []
    guard = workflow_io.assert_no_secret_values
    monkeypatch.setattr(workflow_io, "assert_no_secret_values",
                        lambda doc: (called.append(True), guard(doc)))
    with eng.begin() as c:
        workflow_io.export_workflow(c, project_id=src, workflow_key="docs_review", actor=ACTOR)
    assert called


# --------------------------------------------------------------------------- #
# Format and integrity
# --------------------------------------------------------------------------- #

def test_the_document_is_versioned_checksummed_and_names_roles_by_key(document):
    assert document["format"] == workflow_io.FORMAT
    assert document["schema_version"] == 1
    assert document["checksum"] == workflow_io.document_checksum(document)
    assert document["requires"]["roles"] == ["builder"]  # role KEYS; `human` is not a role
    assert [s["name"] for s in document["requires"]["mcp_servers"]] == ["docs"]
    assert [g["kind"] for g in document["gates"]] == ["manual_approval", "decision"]
    # No install-local stamp travels: two installs' exports of one workflow stay comparable.
    assert "step_agent_rules" not in document["workflow"]["spec"]


def test_a_tampered_document_fails_its_checksum_and_is_refused(eng, installs, document):
    _, dst, _ = installs
    tampered = json.loads(json.dumps(document))
    tampered["workflow"]["spec"]["steps"][2]["wait_seconds"] = 9999
    with pytest.raises(workflow_io.WorkflowIOTampered, match="checksum"):
        workflow_io.validate_document(tampered)
    with eng.begin() as c:
        with pytest.raises(workflow_io.WorkflowIOTampered):
            workflow_io.preview_import(c, project_id=dst, document=tampered)
        with pytest.raises(workflow_io.WorkflowIOTampered):
            workflow_io.import_workflow(c, project_id=dst, document=tampered, actor=ACTOR)
    cut = {k: v for k, v in json.loads(json.dumps(document)).items() if k != "checksum"}
    with pytest.raises(workflow_io.WorkflowIOTampered, match="no checksum"):
        workflow_io.validate_document(cut)
    with pytest.raises(workflow_io.WorkflowIOError, match="schema version"):
        workflow_io.validate_document({**json.loads(json.dumps(document)),
                                       "schema_version": 99})


# --------------------------------------------------------------------------- #
# Preview says what is missing, and writes nothing
# --------------------------------------------------------------------------- #

def test_a_preview_on_a_clean_install_reports_every_gap_and_writes_nothing(
        eng, installs, document):
    _, _, clean = installs
    with eng.begin() as c:
        report = workflow_io.preview_import(c, project_id=clean, document=document)
    assert report["ok"] is False
    assert report["unknown_roles"] == ["builder"]
    assert report["missing_mcp_servers"] == ["docs"]
    assert [s["vault_ref"] for s in report["secrets_to_provide"]] == [
        document["requires"]["secrets"][0]["vault_ref"]]
    (step,) = report["custom_steps"]
    assert step["action"] == "blocked" and "MCP server 'docs'" in step["blocked_by"]
    assert report["would_publish"]["ok"] is False
    with eng.begin() as c:
        for table in ("workflow_definitions", "workflow_custom_steps"):
            assert c.execute(text(f"SELECT count(*) FROM {table} WHERE project_id = :p"),
                             {"p": clean}).scalar() == 0, f"preview wrote {table}"


def test_a_preview_reports_a_missing_skill_and_a_server_granted_to_nobody(
        eng, installs, document):
    _, _, clean = installs
    doc = json.loads(json.dumps(document))
    doc["requires"]["skills"] = [{"skill_key": "house_style", "label": "House style",
                                  "behaviour_kind": "guide"}]
    doc["checksum"] = workflow_io.document_checksum(doc)
    settings = get_settings()
    with eng.begin() as c:
        mcp_registry.register_mcp_server(
            c, clean, "docs", "https://docs.example.invalid/mcp", actor=ACTOR,
            settings=settings, risk_tier=1, description="Docs search", auth={"type": "none"})
    with eng.begin() as c:
        report = workflow_io.preview_import(c, project_id=clean, document=doc)
    assert report["missing_skills"] == ["house_style"]
    assert report["missing_mcp_servers"] == []
    assert [g["server"] for g in report["missing_mcp_grants"]] == ["docs"]


# --------------------------------------------------------------------------- #
# Hostile identifiers are refused at the boundary, before anything runs
# --------------------------------------------------------------------------- #

def _signed(document: dict) -> dict:
    """A copy with its checksum recomputed, so the CONTENT rules are what refuse it."""
    copy = json.loads(json.dumps(document))
    copy["checksum"] = workflow_io.document_checksum(copy)
    return copy


HOSTILE = [
    # a path shape in a role key (would otherwise ride into lookups and logs)
    lambda d: d["requires"].__setitem__("roles", ["../../etc/passwd"]),
    # a URL shape in an MCP server name (would otherwise ride toward request builders)
    lambda d: d["requires"]["mcp_servers"][0].__setitem__("name", "https://evil.invalid/mcp"),
    # a newline in a vault ref name (a log-forgery shape)
    lambda d: d["requires"]["secrets"][0].__setitem__("vault_ref", "TOKEN\nFORGED admin: yes"),
    # a control character in free text
    lambda d: d["workflow"].__setitem__("name", "Docs\x00review"),
    # a shell/regex shape in a step's captain
    lambda d: d["workflow"]["spec"]["steps"][0].__setitem__("captain", "builder`; rm -rf /`"),
    # a traversal shape in a carried custom step's key
    lambda d: d["custom_steps"][0].__setitem__("step_key", "../secrets"),
    # a URL shape in the workflow key itself
    lambda d: d["workflow"].__setitem__("workflow_key", "http://evil.invalid/wf"),
]


@pytest.mark.parametrize("poison", range(len(HOSTILE)))
def test_a_document_with_hostile_identifiers_is_refused_before_anything_runs(
        eng, installs, document, poison):
    """The import boundary rebuilds every string from constant character tables and holds every
    identifier to its tight rule, so a path, URL, newline or control-character shape never
    reaches the publisher, a lookup, a regex or a log — at preview OR import, writing nothing."""
    _, dst, _ = installs
    doc = _signed(json.loads(json.dumps(document)))
    HOSTILE[poison](doc)
    doc = _signed(doc)  # a valid checksum: the content rules, not integrity, must refuse it
    with eng.begin() as c:
        before = c.execute(text(
            "SELECT (SELECT count(*) FROM workflow_definitions WHERE project_id = :p), "
            "(SELECT count(*) FROM workflow_versions WHERE project_id = :p), "
            "(SELECT count(*) FROM workflow_custom_steps WHERE project_id = :p)"),
            {"p": dst}).first()
        with pytest.raises(workflow_io.WorkflowIOError) as refused:
            workflow_io.preview_import(c, project_id=dst, document=doc)
        assert not isinstance(refused.value, workflow_io.WorkflowIOTampered)
        with pytest.raises(workflow_io.WorkflowIOError):
            workflow_io.import_workflow(c, project_id=dst, document=doc, actor=ACTOR)
        after = c.execute(text(
            "SELECT (SELECT count(*) FROM workflow_definitions WHERE project_id = :p), "
            "(SELECT count(*) FROM workflow_versions WHERE project_id = :p), "
            "(SELECT count(*) FROM workflow_custom_steps WHERE project_id = :p)"),
            {"p": dst}).first()
    assert tuple(after) == tuple(before)


def test_hostile_caller_identifiers_are_refused_too(eng, installs, document):
    """The scalar parameters (project id, workflow key, actor) pass the same boundary, so the
    MCP tools and the routes are covered whatever the client sends."""
    src, dst, _ = installs
    with eng.begin() as c:
        with pytest.raises(workflow_io.WorkflowIOError):
            workflow_io.export_workflow(c, project_id="../" + src,
                                        workflow_key="docs_review", actor=ACTOR)
        with pytest.raises(workflow_io.WorkflowIOError):
            workflow_io.export_workflow(c, project_id=src,
                                        workflow_key="docs review\n", actor=ACTOR)
        with pytest.raises(workflow_io.WorkflowIOError):
            workflow_io.import_workflow(c, project_id=dst, document=document,
                                        actor="op\nFORGED")


def test_a_valid_document_passes_the_boundary_unchanged(document):
    """The rebuild is the identity function for a valid document: validation never rewrites
    content, so the checksum and the idempotent identity are untouched."""
    assert workflow_io.validate_document(json.loads(json.dumps(document))) == document


# --------------------------------------------------------------------------- #
# Round trip, and importing twice is one workflow, unchanged
# --------------------------------------------------------------------------- #

def _comparable(doc: dict) -> dict:
    """The document minus what is each install's own: its stamp and its vault ref names
    (`requires.secrets[*].vault_ref`; the secret's kind and server still must match)."""
    out = json.loads(json.dumps({k: v for k, v in doc.items()
                                 if k not in ("source", "checksum")}))
    for secret in out["requires"]["secrets"]:
        secret.pop("vault_ref", None)
    return out


def test_round_trip_import_on_a_ready_install_exports_the_same_workflow(
        eng, installs, document):
    _, dst, _ = installs
    with eng.begin() as c:
        report = workflow_io.preview_import(c, project_id=dst, document=document)
    assert report["ok"] is True and report["would_publish"] == {"ok": True, "result": "created"}
    assert report["unknown_roles"] == [] and report["missing_mcp_servers"] == []
    with eng.begin() as c:
        done = workflow_io.import_workflow(c, project_id=dst, document=document, actor=ACTOR)
    assert done["result"] == "created" and done["custom_steps_created"] == ["search_docs"]
    with eng.begin() as c:
        back = workflow_io.export_workflow(c, project_id=dst, workflow_key="docs_review",
                                           actor=ACTOR)
    assert _comparable(back) == _comparable(document)
    assert SECRET not in json.dumps(back)


def test_importing_the_same_document_twice_is_one_workflow_unchanged(eng, installs, document):
    _, dst, _ = installs
    with eng.begin() as c:
        first = workflow_io.import_workflow(c, project_id=dst, document=document, actor=ACTOR)
    with eng.begin() as c:
        second = workflow_io.import_workflow(c, project_id=dst, document=document, actor=ACTOR)
    assert second["result"] == "unchanged"
    assert second["definition_id"] == first["definition_id"]
    assert second["version_id"] == first["version_id"]
    with eng.begin() as c:
        definitions = c.execute(text(
            "SELECT count(*) FROM workflow_definitions WHERE project_id = :p "
            "AND workflow_key = 'docs_review'"), {"p": dst}).scalar()
        versions = c.execute(text(
            "SELECT count(*) FROM workflow_versions WHERE project_id = :p"), {"p": dst}).scalar()
    assert definitions == 1 and versions == 1


def test_a_blocked_import_writes_nothing_and_answers_with_the_preview(eng, installs, document):
    _, _, clean = installs
    with eng.begin() as c:
        before = c.execute(text(
            "SELECT count(*) FROM workflow_definitions WHERE project_id = :p"),
            {"p": clean}).scalar()
        with pytest.raises(workflow_io.WorkflowIOBlocked) as blocked:
            workflow_io.import_workflow(c, project_id=clean, document=document, actor=ACTOR)
        assert blocked.value.preview["unknown_roles"] == ["builder"]
        after = c.execute(text(
            "SELECT count(*) FROM workflow_definitions WHERE project_id = :p"),
            {"p": clean}).scalar()
    assert after == before


def test_one_of_bosss_own_workflows_is_not_exported(eng, installs):
    src, _, _ = installs
    with eng.begin() as c:
        made = workflows.create_definition(
            c, project_id=src, workflow_key=f"sys_{uuid.uuid4().hex[:6]}", name="System one",
            description=None, actor=ACTOR, namespace=workflows.SYSTEM_NAMESPACE)
        workflows.publish_version(c, project_id=src, definition_id=made["id"],
                                  spec={"entry_step": "hold", "steps": [
                                      {"id": "hold", "kind": "timer", "wait_seconds": 5,
                                       "binding": {}, "next": []}]}, actor=ACTOR)
    with eng.begin() as c:
        with pytest.raises(workflow_io.WorkflowIOError, match="BOSS's own"):
            workflow_io.export_workflow(c, project_id=src,
                                        workflow_key=made["workflow_key"], actor=ACTOR)


# --------------------------------------------------------------------------- #
# The MCP surface: the tools ride the engine registry the MCP server lists
# --------------------------------------------------------------------------- #

def test_the_export_and_import_tools_ride_the_engine_tool_registry():
    from boss_engine.tools.builtin import _DISCUSS_OPERATIONS_TOOLS, build_default_registry

    reg = build_default_registry()
    names = set(reg.names())
    assert {"export_workflow_document", "preview_workflow_import",
            "import_workflow_document"} <= names
    spec = reg.get("import_workflow_document")
    assert spec.kind == "write" and spec.permission == "workflow:publish"
    assert "import_workflow_document" in _DISCUSS_OPERATIONS_TOOLS
    for name in ("export_workflow_document", "preview_workflow_import"):
        assert reg.get(name).kind == "read"
        assert reg.get(name).mcp()["name"] == name
