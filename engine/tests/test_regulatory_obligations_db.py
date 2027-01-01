"""Phase 3 obligations: the register in the knowledge graph (needs a reachable test Postgres; it
skips without one). Synthetic rulebook only; no network, no model."""
from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from boss_engine.db import ensure_schema
from boss_engine.services import regulatory
from boss_engine.services.regulatory import synthetic

P = "proj_reg_obligations"


def _database_url() -> str:
    return os.environ.get("BOSS_KG_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""


@pytest.fixture(scope="module")
def pg_engine():
    url = _database_url()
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
def connection(pg_engine):
    with pg_engine.connect() as conn:
        transaction = conn.begin()
        try:
            conn.execute(text("INSERT INTO orgs (id, name) VALUES ('org_reg_obl', 'Reg Obl')"))
            conn.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES ('ws_reg_obl', 'org_reg_obl', 'Reg Obl')"))
            conn.execute(text(f"INSERT INTO projects (id, workspace_id, name, slug) VALUES "
                              f"('{P}', 'ws_reg_obl', 'Reg Obl', 'reg-obl')"))
            yield conn
        finally:
            transaction.rollback()


def _ingest(connection, version, fmt="pdf", **kw):
    return regulatory.ingest_rulebook(
        connection, project_id=P, payload=synthetic.rulebook_bytes(version, fmt),
        filename=f"v{version}.{fmt}", rulebook_id=synthetic.RULEBOOK_ID, actor_ref="tester",
        synthetic=True, **kw)


def test_ingest_needs_the_pack_and_says_so(connection):
    with pytest.raises(regulatory.ObligationRefused, match="banking-regulatory"):
        _ingest(connection, "1.0")


def test_ingest_stores_obligations_as_governed_nodes_with_their_source(connection):
    regulatory.ensure_pack(connection, project_id=P)
    first = _ingest(connection, "1.0")
    assert first["created"] and first["obligation_count"] == 7 and first["previous_version"] is None
    listed = regulatory.list_obligations(connection, project_id=P)
    assert listed["total"] == 7
    one = next(o for o in listed["obligations"] if o["key"] == "2.1")
    assert one["source"]["section"] == "2" and one["source"]["heading"] == "Incident reporting"
    assert one["source"]["version"] == "1.0" and one["source"]["document"] == synthetic.TITLE
    assert one["obligation_key"] == f"{synthetic.RULEBOOK_ID}:2.1" and one["synthetic"] is True
    assert regulatory.get_obligation(connection, project_id=P, obligation_id=one["id"]) == one
    tier, edges = connection.execute(text(
        "SELECT (SELECT trust_tier FROM kg_nodes WHERE id = :i), "
        "(SELECT count(*) FROM kg_edges WHERE project_id = :p AND kind = 'contains' AND dst_id = :i)"),
        {"i": one["id"], "p": P}).one()
    assert tier == "governed" and edges == 1
    audit = connection.execute(text("SELECT count(*) FROM kg_audit WHERE project_id = :p AND action = 'obligations.ingest'"),
                               {"p": P}).scalar_one()
    assert audit == 1


def test_a_new_version_yields_a_diff_and_versions_never_overwrite(connection):
    synthetic.ingest_synthetic(connection, project_id=P)
    books = regulatory.list_rulebooks(connection, project_id=P)
    assert [b["version"] for b in books] == ["2.0", "1.0"]
    latest = regulatory.list_obligations(connection, project_id=P)
    assert latest["total"] == 7 and {o["version"] for o in latest["obligations"]} == {"2.0"}
    old = regulatory.list_obligations(connection, project_id=P, version="1.0")
    assert {o["key"] for o in old["obligations"]} >= {"3.2"}
    d = regulatory.diff_versions(connection, project_id=P, rulebook_id=synthetic.RULEBOOK_ID,
                                 from_version="1.0", to_version="2.0")
    assert [o["key"] for o in d["added"]] == synthetic.EXPECTED_DIFF["added"]
    assert [o["key"] for o in d["removed"]] == synthetic.EXPECTED_DIFF["removed"]
    assert [c["key"] for c in d["changed"]] == synthetic.EXPECTED_DIFF["changed"]


def test_ingest_result_carries_the_diff_against_the_previous_version(connection):
    regulatory.ensure_pack(connection, project_id=P)
    _ingest(connection, "1.0")
    second = _ingest(connection, "2.0", fmt="html")
    assert second["previous_version"] == "1.0" and second["diff"]["summary"]["added"] == 1
    assert second["diff"]["summary"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 5}


def test_same_file_twice_is_a_no_op_and_a_different_file_for_a_version_is_refused(connection):
    regulatory.ensure_pack(connection, project_id=P)
    _ingest(connection, "1.0")
    again = _ingest(connection, "1.0")
    assert again["created"] is False
    assert regulatory.list_obligations(connection, project_id=P)["total"] == 7
    changed = synthetic.rulebook_text("1.0").replace("12 months", "6 months").encode()
    with pytest.raises(regulatory.ObligationRefused, match="different file"):
        regulatory.ingest_rulebook(connection, project_id=P, payload=changed, filename="x.txt",
                                   rulebook_id=synthetic.RULEBOOK_ID, actor_ref="tester")
    replaced = regulatory.ingest_rulebook(connection, project_id=P, payload=changed, filename="x.txt",
                                          rulebook_id=synthetic.RULEBOOK_ID, actor_ref="tester", replace=True)
    assert replaced["created"]
    texts = [o["text"] for o in regulatory.list_obligations(connection, project_id=P)["obligations"]]
    assert any("6 months" in t for t in texts) and not any("12 months" in t for t in texts)


def test_filters_and_paging(connection):
    synthetic.ingest_synthetic(connection, project_id=P)
    lst = lambda **kw: regulatory.list_obligations(connection, project_id=P, **kw)  # noqa: E731
    assert [o["key"] for o in lst(type="prohibition")["obligations"]] == ["2.2"]
    assert lst(data_class="personal_data")["total"] == 1
    assert lst(query="identity")["total"] == 1
    assert lst(limit=2, offset=1)["total"] == 7 and len(lst(limit=2, offset=1)["obligations"]) == 2
    with pytest.raises(regulatory.ObligationRefused):
        lst(type="nonsense")


def test_unknown_things_are_lookup_errors(connection):
    regulatory.ensure_pack(connection, project_id=P)
    _ingest(connection, "1.0")
    with pytest.raises(LookupError):
        regulatory.get_obligation(connection, project_id=P, obligation_id="kgn_missing")
    with pytest.raises(LookupError, match="no ingested version"):
        regulatory.diff_versions(connection, project_id=P, rulebook_id=synthetic.RULEBOOK_ID,
                                 from_version="1.0", to_version="9.0")


def test_a_model_assisted_ingest_is_a_proposal_not_governed(connection):
    from boss_engine.services.regulatory import refine

    regulatory.ensure_pack(connection, project_id=P)
    out = _ingest(connection, "1.0", refiner=refine.make_refiner(lambda prompt: "{}"))
    tiers = connection.execute(text(
        "SELECT DISTINCT trust_tier FROM kg_nodes WHERE project_id = :p AND kind = 'obligation'"),
        {"p": P}).scalars().all()
    assert out["obligation_count"] == 7 and tiers == ["inferred"]
