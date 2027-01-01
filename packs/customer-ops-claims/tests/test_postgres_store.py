"""The Postgres store keeps MemoryStore's semantics: the same service flow, the hash chain and
its append-only trigger. Runs where a Postgres is given (CI's packs job sets
CLAIMS_TEST_DATABASE_URL); without one it says so and skips."""
from __future__ import annotations

import os
import uuid

import pytest

URL = os.environ.get("CLAIMS_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="CLAIMS_TEST_DATABASE_URL is not set")


@pytest.fixture
def pg_url():
    import psycopg
    name = "claims_test_" + uuid.uuid4().hex[:8]
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    base, _, _ = URL.rpartition("/")
    yield f"{base}/{name}"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_the_journey_runs_on_postgres(pg_url, clock):
    from conftest import fnol_payload, live_policy, make_service
    from claims_app.pg_store import PostgresStore, migrate
    migrate(pg_url)
    migrate(pg_url)                                             # idempotent
    service = make_service(clock, {"rules": {"auto_assign": False}},
                           store=PostgresStore(pg_url))
    intake = {"id": "stf_intake_agent_1", "kind": "user", "role": "intake_agent"}
    senior = {"id": "stf_senior_adjuster_1", "kind": "user", "role": "senior_adjuster"}
    adjuster = {"id": "stf_adjuster_1", "kind": "user", "role": "adjuster"}
    claim = service.submit_fnol(intake, fnol_payload(live_policy(service, clock), clock))
    doc = service.add_document(intake, claim["id"], kind="invoice", filename="i.pdf",
                               content=b"%PDF-1.4 synthetic", declared_type="application/pdf")
    assert service.store.get_blob(doc["id"]) == b"%PDF-1.4 synthetic"
    service.assign(senior, claim["id"], adjuster["id"])
    service.record_contact(adjuster, claim["id"], "Called.")
    service.set_reserve(adjuster, claim["id"], 150_000, "Estimate.")
    payout = service.request_payout(adjuster, claim["id"], amount_minor=120_037,
                                    payee_name="A Sampleton", payee_account="ZZ00EXAMPLE1111",
                                    final=True, reason="Repair paid.")
    service.decide_approval(senior, payout["approval_id"], "approve")
    assert service.store.get("claim", claim["id"])["state"] == "payment_pending"
    assert service.store.list("claim", queue="fast_track")[0]["id"] == claim["id"]
    auditor = {"id": "stf_auditor_1", "kind": "user", "role": "auditor"}
    trail = service.audit_trail(auditor, claim["id"])
    assert trail["chain_ok"] and len(trail["events"]) >= 8


def test_the_audit_table_is_append_only(pg_url):
    import psycopg
    from claims_app.pg_store import PostgresStore, migrate
    migrate(pg_url)
    store = PostgresStore(pg_url)
    store.append_audit({"action": "x", "claim_id": "c"})
    with psycopg.connect(pg_url) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE claims_audit SET body = '{}'::jsonb")
    with psycopg.connect(pg_url) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("DELETE FROM claims_audit")
