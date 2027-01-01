"""The disputes pack's rules, each as a class: the state machine refuses with what is allowed,
no agent identity makes any decision, a cardholder sees only their own disputes, read-only and
admin roles work nothing, a refusal leaves nothing behind, the configuration comes only from a
valid overlay, a restarted connector is replayed from the app's record, and money code is
tier 3 for a governed build."""
from __future__ import annotations

import os
import uuid

import pytest

from ._support import CUSTOMER, CUSTOMER_USER, PACK_ROOT, REPO_ROOT, Desk  # noqa: I001

from disputes_app.config import ConfigError, load_manifest, settings_from  # noqa: E402
from disputes_app.domain import DECISIONS  # noqa: E402
from disputes_app.network import reset_connectors  # noqa: E402
from disputes_app.store import MemoryStore, PostgresStore  # noqa: E402


@pytest.fixture()
def desk() -> Desk:
    return Desk()


def test_an_invalid_move_answers_409_with_the_allowed_moves(desk):
    dispute_id = desk.intake()["dispute"]["id"]
    res = desk.call("POST", f"/disputes/{dispute_id}/representment", "usr_analyst1",
                    {"evidence": "x"})
    assert res.status_code == 409
    body = res.json()
    assert body["error"] == "invalid_transition"
    assert "claim" in body["allowed"] and "record_representment" not in body["allowed"]


def test_no_agent_identity_makes_any_decision(desk):
    dispute_id = desk.intake()["dispute"]["id"]
    approval = desk.approval_for(dispute_id, "provisional_credit")
    desk.ok("POST", f"/disputes/{dispute_id}/claim", "usr_analyst1")
    attempts = {
        "file_chargeback": ("POST", f"/disputes/{dispute_id}/chargeback", {}),
        "network_decision": ("POST", f"/disputes/{dispute_id}/network-decision", {}),
        "reject": ("POST", f"/disputes/{dispute_id}/reject", {"reason": "x"}),
        "propose_payment": ("POST", f"/disputes/{dispute_id}/payments",
                            {"kind": "refund", "reason": "x"}),
        "approve": ("POST", f"/approvals/{approval['id']}/approve", {}),
        "reject_approval": ("POST", f"/approvals/{approval['id']}/reject", {"comment": "x"}),
    }
    assert set(attempts) == set(DECISIONS), "every decision is tried"
    for name, (method, path, body) in attempts.items():
        res = desk.call(method, path, "agt_assistant", body)
        assert res.status_code == 403, name
        assert res.json()["error"] == "agent_cannot_decide", name
    assert desk.dispute(dispute_id)["state"] == "in_review"


def test_a_cardholder_sees_only_their_own_disputes(desk):
    mine = desk.intake(CUSTOMER_USER)["dispute"]["id"]
    other_customer = "cus_00070001"
    other_txn = desk.open_txn(customer=other_customer)
    theirs = desk.intake(txn=other_txn)["dispute"]["id"]
    assert [d["id"] for d in desk.ok("GET", "/disputes", CUSTOMER_USER)] == [mine]
    for path in (f"/disputes/{theirs}",):
        assert desk.call("GET", path, CUSTOMER_USER).status_code == 404
    res = desk.call("POST", f"/disputes/{theirs}/evidence", CUSTOMER_USER,
                    {"kind": "receipt", "title": "x"})
    assert res.status_code == 404
    res = desk.call("GET", f"/customers/{other_customer}/transactions", CUSTOMER_USER)
    assert res.status_code == 404
    res = desk.call("POST", "/disputes", CUSTOMER_USER, {
        "customer_id": other_customer, "transaction_id": other_txn["id"],
        "reason_code": "13.1", "description": "x"})
    assert res.status_code in (404, 409)          # their own customer id is used, never the body's


@pytest.mark.parametrize("user", ["usr_auditor1", "usr_admin1"])
def test_read_only_and_admin_roles_work_no_dispute(desk, user):
    dispute_id = desk.intake()["dispute"]["id"]
    assert desk.call("GET", f"/disputes/{dispute_id}", user).status_code == 200
    res = desk.call("POST", f"/disputes/{dispute_id}/claim", user)
    assert res.status_code == 403 and res.json()["error"] == "forbidden"


def test_no_user_is_a_401(desk):
    assert desk.call("GET", "/disputes", None).status_code == 401
    assert desk.call("GET", "/disputes", "usr_nobody").status_code == 401


def test_only_an_admin_moves_the_sandbox_clock_and_only_forward(desk):
    assert desk.call("POST", "/sandbox/clock", "usr_manager1",
                     {"now": "2025-05-01T00:00:00Z"}).status_code == 403
    desk.advance("2025-05-01T00:00:00Z")
    res = desk.call("POST", "/sandbox/clock", "usr_admin1", {"now": "2025-04-01T00:00:00Z"})
    assert res.status_code == 409


def test_a_refusal_part_way_leaves_nothing_behind(desk):
    dispute_id = desk.intake()["dispute"]["id"]
    desk.ok("POST", f"/disputes/{dispute_id}/claim", "usr_analyst1")
    before = (desk.dispute(dispute_id), len(desk.store.audit), dict(desk.store.counters))
    res = desk.call("POST", f"/disputes/{dispute_id}/evidence", "usr_analyst1",
                    {"kind": "receipt", "title": "x", "content_base64": "not base64!"})
    assert res.status_code == 422
    assert (desk.dispute(dispute_id), len(desk.store.audit),
            dict(desk.store.counters)) == before


def test_one_open_dispute_per_payment(desk):
    txn = desk.open_txn()
    desk.intake(txn=txn)
    res = desk.call("POST", "/disputes", "usr_rep1", {
        "customer_id": CUSTOMER, "transaction_id": txn["id"], "reason_code": "13.1",
        "description": "again"})
    assert res.status_code == 409 and res.json()["error"] == "duplicate"


def test_the_overlay_is_the_only_configuration_and_it_is_checked():
    with pytest.raises(ConfigError) as err:
        settings_from(load_manifest(), {"limits": {"no_such_limit": 1}})
    assert "no_such_limit" in str(err.value)
    with pytest.raises(ConfigError):
        settings_from(load_manifest(), {"limits": {"approval_limit_analyst_usd": "lots"}})
    desk = Desk({"fields": {"intake_extra_fields": [
        {"key": "branch_code", "label": "Branch code", "required": True}]},
        "rules": {"offer_provisional_credit": False}})
    res = desk.call("POST", "/disputes", "usr_rep1", {
        "customer_id": CUSTOMER, "transaction_id": desk.open_txn()["id"],
        "reason_code": "13.1", "description": "x"})
    assert res.status_code == 422 and res.json()["error"] == "missing_field"
    out = desk.intake(fields={"branch_code": "B-042"})["dispute"]
    assert out["fields"] == {"branch_code": "B-042"}
    assert out["provisional_credit"]["status"] == "not_offered"
    assert desk.approvals() == []


def test_the_shipped_example_overlay_runs():
    import yaml

    overlay = yaml.safe_load((PACK_ROOT / "overlay.example.yaml").read_text())
    desk = Desk(overlay)
    assert desk.settings.approval_limit_usd("analyst") == 500
    assert desk.ok("GET", "/config", "usr_rep1")["branding"]["bank_name"] == \
        "Example Savings Bank"


def test_a_restarted_connector_is_replayed_from_the_apps_record(desk):
    dispute_id = desk.intake(code="13.3")["dispute"]["id"]
    credit = desk.approval_for(dispute_id, "provisional_credit")
    desk.ok("POST", f"/approvals/{credit['id']}/approve", desk.checker_for(credit))
    desk.file(dispute_id)
    reset_connectors()                               # the mocks forget everything
    desk.ok("POST", f"/disputes/{dispute_id}/representment", "usr_analyst1",
            {"evidence": "Signed delivery note (synthetic)."})
    reset_connectors()
    closed = desk.ok("POST", f"/disputes/{dispute_id}/network-decision", "usr_analyst1",
                     {"outcome": "merchant_won"})
    assert closed["state"] == "closed_lost"
    reset_connectors()
    reversal = desk.approval_for(dispute_id, "reverse_credit")
    desk.ok("POST", f"/approvals/{reversal['id']}/approve", desk.checker_for(reversal))
    assert desk.dispute(dispute_id)["provisional_credit"]["status"] == "reversed"


def test_no_database_is_a_loud_refusal_never_an_in_memory_fallback(monkeypatch):
    """The app never picks the in-memory store by itself: without DATABASE_URL it refuses to
    start, naming why. The in-memory store exists for tests, passed explicitly."""
    from disputes_app.main import build_service
    from disputes_app import main as app_main

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        build_service(settings_from(load_manifest(), {}))
    assert "MemoryStore" not in app_main.__dict__, "the app module must not reach for it"


def test_a_stale_write_is_a_conflict_never_an_overwrite():
    store = MemoryStore()
    with store.unit() as tx:
        tx.put("dispute", {"id": "DSP-1", "state": "submitted"})
    with store.unit() as tx:
        a = tx.get("dispute", "DSP-1")
        b = tx.get("dispute", "DSP-1")
        tx.put("dispute", dict(a, state="in_review"))
        with pytest.raises(Exception) as err:
            tx.put("dispute", dict(b, state="rejected"))
    assert getattr(err.value, "code", "") == "conflict"


def _test_pg_url() -> str:
    for name in ("BOSS_TEST_DATABASE_URL", "DATABASE_URL"):
        url = os.environ.get(name, "")
        if url and "test" in url.rsplit("/", 1)[-1]:
            return url
    return ""


def test_the_journey_holds_on_postgres():
    url = _test_pg_url()
    if not url:
        pytest.skip("no test database (BOSS_TEST_DATABASE_URL)")
    schema = f"disputes_t_{uuid.uuid4().hex[:10]}"
    store = PostgresStore(url, schema=schema)
    try:
        store.migrate()
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"test database unreachable: {type(error).__name__}")
    try:
        store.migrate()                                  # idempotent
        assert store.ready()
        desk = Desk(store=store)
        dispute_id = desk.intake()["dispute"]["id"]
        credit = desk.approval_for(dispute_id, "provisional_credit")
        desk.ok("POST", f"/approvals/{credit['id']}/approve", desk.checker_for(credit))
        desk.file(dispute_id)
        assert desk.dispute(dispute_id)["state"] == "chargeback_filed"
        assert desk.ok("GET", "/audit/verify", "usr_auditor1")["ok"] is True
        import psycopg

        with psycopg.connect(store.url) as conn:
            conn.execute(f"SET search_path TO {schema}")
            with pytest.raises(psycopg.Error):
                conn.execute("UPDATE disputes_audit SET event = '{}'::jsonb")
    finally:
        import psycopg

        with psycopg.connect(store.url, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


@pytest.mark.parametrize("path", [
    "app/disputes_app/payments/__init__.py",
    "app/disputes_app/approvals/__init__.py",
    "app/disputes_app/auth/__init__.py",
    "app/migrations/002_more.sql",
])
def test_money_approvals_and_auth_code_is_tier_3_for_a_governed_build(path):
    """Payments stay high-risk: a build that touches them needs a person and two at merge,
    in the pack's own repository and in this one."""
    from boss_engine.services import change_risk

    pack = change_risk.load(PACK_ROOT)
    assert change_risk.gate_tier(rigor_tier=1, paths=[path], area_map=pack).tier == 3
    here = change_risk.load(REPO_ROOT)
    in_repo = "packs/customer-ops-disputes/" + path
    assert change_risk.gate_tier(rigor_tier=1, paths=[in_repo], area_map=here).tier == 3
    assert change_risk.gate_tier(rigor_tier=1, paths=["app/disputes_app/web/app.js"],
                                 area_map=pack).tier < 3
