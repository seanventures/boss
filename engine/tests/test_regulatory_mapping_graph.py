"""The control library and the mappings in the knowledge graph (Phase 3, mapping stream).

Needs a reachable Postgres (skips without one); every test runs in a transaction it rolls back.
The code graph is the real one: the synthetic repository is indexed with code_index.
"""
from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from boss_engine.db import ensure_schema
from boss_engine.services.knowledge.code_index import index_files
from boss_engine.services.knowledge.store import PostgresKnowledgeStore
from boss_engine.services.regulatory.mapping import library, mappings, synthetic, trace
from boss_engine.services.regulatory.mapping.model import MappingError, NotFound

STORE = PostgresKnowledgeStore()
P = "proj_reg_mapping"


@pytest.fixture(scope="module")
def pg_engine():
    url = os.environ.get("BOSS_KG_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not url:
        pytest.skip("DATABASE_URL must be set to a reachable postgres for these tests")
    engine = create_engine(url, future=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        pytest.skip(f"postgres is not reachable: {exc.__class__.__name__}")
    ensure_schema(engine)
    return engine


@pytest.fixture()
def c(pg_engine):
    with pg_engine.connect() as conn:
        transaction = conn.begin()
        try:
            conn.execute(text("INSERT INTO orgs (id, name) VALUES ('org_reg_map', 'Reg map')"))
            conn.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES ('ws_reg_map', 'org_reg_map', 'Reg map')"))
            conn.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                              f"VALUES ('{P}', 'ws_reg_map', 'Reg map', 'reg-map')"))
            yield conn
        finally:
            transaction.rollback()


def _library(c):
    content = library.export_controls(synthetic.CONTROLS, "json")
    return library.import_controls(c, project_id=P, content=content, fmt="json", actor_ref="compliance_lead")


def _code(c):
    index_files(c, STORE, project_id=P, files=synthetic.CODE_FILES)


def _audit(c, action):
    return c.execute(text("SELECT actor_kind, actor_ref, detail FROM kg_audit WHERE project_id = :p AND action = :a "
                          "ORDER BY created_at"), {"p": P, "a": action}).mappings().all()


def test_the_library_imports_lists_updates_and_deletes_with_an_audit_trail(c):
    result = _library(c)
    assert len(result["created"]) == 30 and not result["updated"]
    assert len(library.list_controls(c, project_id=P)) == 30
    assert [x["control_id"] for x in library.list_controls(c, project_id=P, domain="third_party")][:2] == ["TPM-01", "TPM-02"]
    assert library.list_controls(c, project_id=P, q="multi-factor authentication")[0]["control_id"] == "ACC-01"
    again = library.import_controls(c, project_id=P, content=library.export_controls(synthetic.CONTROLS, "csv"),
                                    fmt="csv", actor_ref="compliance_lead")
    assert len(again["updated"]) == 30 and not again["created"]
    control = library.update_control(c, project_id=P, control_id="ACC-01", changes={"frequency": "daily", "status": "retired"},
                                     actor_ref="compliance_lead")
    assert control["frequency"] == "daily" and control["status"] == "retired" and control["trust_tier"] == "governed"
    assert _audit(c, "regulatory.control.update")[0]["detail"]["changed"] == ["control_status", "frequency"]
    with pytest.raises(MappingError):
        library.create_control(c, project_id=P, control=synthetic.CONTROLS[1], actor_ref="compliance_lead")
    library.delete_control(c, project_id=P, control_id="ACC-01", actor_ref="compliance_lead")
    with pytest.raises(NotFound):
        library.get_control(c, project_id=P, control_id="ACC-01")
    assert _audit(c, "regulatory.control.delete")[0]["actor_ref"] == "compliance_lead"


def test_a_bad_row_refuses_the_whole_import_and_writes_nothing(c):
    rows = [dict(synthetic.CONTROLS[0]), {**synthetic.CONTROLS[1], "type": "maybe"}]
    import json
    with pytest.raises(MappingError) as info:
        library.import_controls(c, project_id=P, content=json.dumps(rows), fmt="json", actor_ref="x")
    assert "row 2" in str(info.value)
    assert library.list_controls(c, project_id=P) == []
    preview = library.import_controls(c, project_id=P, content=json.dumps(rows[:1]), fmt="json", actor_ref="x", dry_run=True)
    assert preview["created"] == ["ACC-01"] and library.list_controls(c, project_id=P) == []


def test_the_mapper_proposes_and_a_person_confirms_with_an_audit_row(c):
    _library(c)
    _code(c)
    obligations = [{k: v for k, v in o.items() if k != "expect_controls"} for o in synthetic.OBLIGATIONS]
    dry = mappings.propose(c, project_id=P, obligations=obligations, code=True, dry_run=True)
    assert dry["written"] == {"obligation_control": 0, "control_code": 0} and dry["obligation_proposals"]
    assert mappings.list_mappings(c, project_id=P) == []
    run = mappings.propose(c, project_id=P, obligations=obligations, code=True)
    assert run["written"]["obligation_control"] >= 12 and run["written"]["control_code"] >= 11
    proposed = mappings.list_mappings(c, project_id=P, status="proposed", obligation_id="SYN-OB-001")
    assert proposed[0]["control_id"] == "ACC-01" and proposed[0]["status"] == "proposed"
    assert proposed[0]["rationale"] and 0 < proposed[0]["confidence"] <= 1 and proposed[0]["confirmed_by"] is None
    # a second run writes nothing new: existing edges are never overwritten
    second = mappings.propose(c, project_id=P, obligations=obligations, code=True)
    assert second["written"] == {"obligation_control": 0, "control_code": 0} and second["skipped_existing"] > 0

    done = mappings.confirm(c, project_id=P, mapping_id=proposed[0]["mapping_id"], actor_ref="owner_one",
                            actor_role="compliance_officer", note="wording matches")
    assert done["status"] == "confirmed" and done["confirmed_by"] == "owner_one" and done["confirmed_role"] == "compliance_officer"
    audit = _audit(c, "regulatory.mapping.confirm")
    assert len(audit) == 1 and audit[0]["actor_kind"] == "person" and audit[0]["actor_ref"] == "owner_one"
    assert audit[0]["detail"]["from"] == "proposed" and audit[0]["detail"]["to"] == "confirmed"
    tier = c.execute(text("SELECT trust_tier FROM kg_edges WHERE id = :i"), {"i": done["mapping_id"]}).scalar()
    assert tier == "governed"
    with pytest.raises(MappingError):
        mappings.confirm(c, project_id=P, mapping_id=done["mapping_id"], actor_ref="owner_one")
    with pytest.raises(MappingError):
        mappings.confirm(c, project_id=P, mapping_id=proposed[0]["mapping_id"], actor_ref=mappings.MAPPER)


def test_a_rejection_is_kept_so_the_mapper_does_not_propose_it_again(c):
    _library(c)
    ob = [{"id": "SYN-OB-001", "text": synthetic.OBLIGATIONS[0]["text"], "section": "5.1(a)"}]
    mappings.propose(c, project_id=P, obligations=ob)
    top = mappings.list_mappings(c, project_id=P, status="proposed")[0]
    rejected = mappings.reject(c, project_id=P, mapping_id=top["mapping_id"], actor_ref="owner_one", note="not this one")
    assert rejected["status"] == "rejected" and rejected["rejected_by"] == "owner_one" and rejected["note"] == "not this one"
    again = mappings.propose(c, project_id=P, obligations=ob)
    assert again["skipped_existing"] >= 1
    assert [m["mapping_id"] for m in mappings.list_mappings(c, project_id=P, status="proposed")].count(top["mapping_id"]) == 0
    assert len(_audit(c, "regulatory.mapping.reject")) == 1
    # a person can reconsider: rejected -> confirmed, recorded with the history
    back = mappings.confirm(c, project_id=P, mapping_id=top["mapping_id"], actor_ref="owner_two")
    assert back["status"] == "confirmed" and back["rejected_by"] is None
    assert [a["detail"]["from"] for a in _audit(c, "regulatory.mapping.confirm")] == ["rejected"]


def test_traceability_runs_both_ways_over_the_code_graph(c):
    _library(c)
    _code(c)
    ob = {"id": "SYN-OB-003", "text": synthetic.OBLIGATIONS[2]["text"], "section": "5.2"}
    sym = "symbol:payments/release.py:assert_creator_is_not_approver"
    mappings.add_mapping(c, project_id=P, control_id="ACC-06", obligation=ob, actor_ref="owner_one", actor_role="operations_manager",
                         rationale="payment separation")
    mappings.add_mapping(c, project_id=P, control_id="ACC-06", code_key=sym, actor_ref="owner_one")
    mappings.propose(c, project_id=P, code=True)   # proposals for the rest, ACC-06's confirmed edge stays

    forward = trace.obligation_trace(c, project_id=P, obligation_id="SYN-OB-003")
    assert forward["covered"] and [x["control_id"] for x in forward["controls"]] == ["ACC-06"]
    assert [x["key"] for x in forward["controls"][0]["code"]] == [sym]
    assert forward["controls"][0]["mapping"]["confirmed_by"] == "owner_one"

    backward = trace.code_trace(c, project_id=P, code_key=sym)
    assert [x["control_id"] for x in backward["controls"]] == ["ACC-06"]
    assert [o["obligation_id"] for o in backward["controls"][0]["obligations"]] == ["SYN-OB-003"]
    # asking about the FILE finds the controls mapped to a function in it
    via_file = trace.code_trace(c, project_id=P, code_key="file:payments/release.py")
    assert [x["control_id"] for x in via_file["controls"]] == ["ACC-06"] and via_file["controls"][0]["via"][0]["key"] == sym
    # proposals are invisible to a trace until asked for
    assert trace.code_trace(c, project_id=P, code_key="symbol:auth/mfa.py:require_second_factor")["controls"] == []
    loose = trace.code_trace(c, project_id=P, code_key="symbol:auth/mfa.py:require_second_factor", include_proposed=True)
    assert "ACC-01" in [x["control_id"] for x in loose["controls"]]
    both = trace.control_trace(c, project_id=P, control_id="ACC-06")
    assert [o["obligation_id"] for o in both["obligations"]] == ["SYN-OB-003"] and both["code"][0]["key"] == sym
    with pytest.raises(NotFound):
        trace.obligation_trace(c, project_id=P, obligation_id="nope")
    assert [o["id"] for o in mappings.unmapped_obligations(c, project_id=P, obligations=[ob, synthetic.OBLIGATIONS[0]])] == ["SYN-OB-001"]


def test_a_control_with_confirmed_mappings_is_not_deleted_without_force(c):
    _library(c)
    mappings.add_mapping(c, project_id=P, control_id="CHG-01", actor_ref="owner_one",
                         obligation={"id": "SYN-OB-004", "text": synthetic.OBLIGATIONS[3]["text"]})
    with pytest.raises(MappingError):
        library.delete_control(c, project_id=P, control_id="CHG-01", actor_ref="owner_one")
    library.delete_control(c, project_id=P, control_id="CHG-01", actor_ref="owner_one", force=True)
    assert mappings.list_mappings(c, project_id=P, control_id="CHG-01") == []


def test_a_confirmed_mapping_lifts_the_next_proposal_in_the_same_clause(c):
    _library(c)
    a = {"id": "S-A", "text": "Records of customer transactions must be retained for the required period.", "section": "7.1(a)"}
    b = {"id": "S-B", "text": "Customer transaction records must be kept.", "section": "7.1(b)"}
    cold = mappings.propose(c, project_id=P, obligations=[b], dry_run=True)["obligation_proposals"]
    mappings.add_mapping(c, project_id=P, control_id="REC-01", obligation=a, actor_ref="owner_one")
    warm = mappings.propose(c, project_id=P, obligations=[b], dry_run=True)["obligation_proposals"]
    score = lambda rows: next(r["confidence"] for r in rows if r["control_id"] == "REC-01")  # noqa: E731
    assert score(warm) > score(cold)
