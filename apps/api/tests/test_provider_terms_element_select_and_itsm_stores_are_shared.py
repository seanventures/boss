"""Provider terms, the element-select ledger and the ITSM stores are shared by every API process
(BOSSAPP-1642, 2026-12-10).

Each kept its truth in one process: provider_terms._TERMS (facts, disclosures, the one run a
disclosure allows), gap_1242.default_service (receipts by dedupe key, the reserved budget, the
marks), itsm_connectors._RECEIPT_STORE and _SN_ADAPTERS (idempotent receipts, ChangeSet <-> CR
links). A disclosure shown on one worker was unknown on the next; a change replayed on another
worker reserved and wrote twice; an approval landing on another worker found no link. Real separate
processes (api_process_child) write; this process reads, dedupes and replays.

Real Postgres; no vendor, no network.
"""
from __future__ import annotations

import uuid

from apps.api.tests.test_background_jobs_run_once_across_api_processes import api_workers, ask


def disclose_in_sibling(engine, project: str) -> dict:
    from boss_engine.services.provider_terms import get_terms

    terms = get_terms()
    terms.record(project, "acme-models", region="eu-north", log_retention="30 days", may_train="no")
    return terms.disclose(project, "acme-models", "summarise the incident")


def run_in_sibling(engine, project: str, disclosure_id: str) -> dict:
    from boss_engine.services.provider_terms import get_terms

    return get_terms().start_run(project, disclosure_id)


def test_a_disclosure_made_in_a_sibling_is_shown_and_run_once_here(engine):
    from boss_engine.services.provider_terms import get_terms

    project = f"proj_terms{uuid.uuid4().hex[:6]}"
    with api_workers(2) as (a, b):
        disc = ask(a, "call", f"{__name__}:disclose_in_sibling", project)
        terms = get_terms()
        assert terms.project_of(disc["disclosure_id"]) == project
        assert terms.facts(project, "acme-models")["region"] == "eu-north"
        again = terms.disclose(project, "acme-models", "summarise the incident")
        assert again["disclosure_id"] == disc["disclosure_id"], "deduped across processes"
        terms.mark_shown(project, disc["disclosure_id"])
        first = ask(b, "call", f"{__name__}:run_in_sibling", project, disc["disclosure_id"])
        here = terms.start_run(project, disc["disclosure_id"])
    assert first["deduped"] is False
    assert here["deduped"] is True and here["run_id"] == first["run_id"], "one run, whoever asks"


def apply_in_sibling(engine, scope: str, change: str) -> dict:
    from boss_engine.services.element_select import ChangeRequest, SharedElementSelectService

    svc = SharedElementSelectService(scope)
    return svc.apply(ChangeRequest(org_id="org", workspace_id="local", project_id="p",
                                   preview_id="proof-hearth", element_id="headline",
                                   action="edit", change=change, actor="founder"))


def test_a_change_applied_in_two_siblings_is_one_receipt_and_one_budget(engine):
    from boss_engine.services.element_select import SharedElementSelectService

    scope = f"test-{uuid.uuid4().hex[:6]}"
    with api_workers(2) as (a, b):
        first = ask(a, "call", f"{__name__}:apply_in_sibling", scope, "Bread, honestly.")
        replay = ask(b, "call", f"{__name__}:apply_in_sibling", scope, "Bread, honestly.")
        other = ask(b, "call", f"{__name__}:apply_in_sibling", scope, "Still warm.")
    assert first["reused"] is False and replay["reused"] is True and replay["id"] == first["id"]
    svc = SharedElementSelectService(scope)
    assert svc.effect_count == 2, "the replay wrote no second effect"
    assert svc.reserved_usd_micros == 2 * first["reserved_usd_micros"], "one budget"
    sheet = svc.sheet("proof-hearth")
    assert {e["id"]: e["text"] for e in sheet["elements"]}["headline"] == "Still warm."
    assert other["reused"] is False
    svc.reset()


def receipt_in_sibling(engine, org: str, key: str) -> dict:
    from boss_engine.connectors.itsm_enterprise import DbReceiptStore, Receipt

    got = DbReceiptStore().put(Receipt(receipt_id=f"rcpt_{key}", org_id=org, project_id="p",
                                       provider="servicenow", action="propose_cr", dedupe_key=key,
                                       effect_kind="itsm.servicenow.cr_create", status="completed",
                                       provider_ref="CHG0000001", payload_hash="h"))
    return {"receipt_id": got.receipt_id, "replayed": got.replayed}


def link_in_sibling(engine, org: str, changeset: str) -> bool:
    from boss_engine.connectors.itsm_enterprise import (
        ChangeRequestLink,
        CredentialConfig,
        DbServiceNowChangeAdapter,
        ServiceNowConfig,
    )

    adapter = DbServiceNowChangeAdapter(ServiceNowConfig(
        org_id=org, project_id="p", instance_url="https://acme.service-now.com",
        credential=CredentialConfig(token="t")))
    adapter.register_link(ChangeRequestLink(
        changeset_id=changeset, org_id=org, project_id="p", sys_id=f"sys_{changeset}",
        cr_number="CHG0000001", cr_state="New", boss_state="proposed", decision_state="pending",
        target_environment="production", risk_level="low", rollback_plan="revert"))
    return True


def test_an_itsm_receipt_and_link_made_in_a_sibling_hold_here(engine):
    from boss_engine.connectors.itsm_enterprise import (
        CredentialConfig,
        DbReceiptStore,
        DbServiceNowChangeAdapter,
        Receipt,
        ServiceNowConfig,
    )

    org, key, changeset = f"org_{uuid.uuid4().hex[:6]}", f"k_{uuid.uuid4().hex[:6]}", "cs_1"
    with api_workers(1) as (sibling,):
        made = ask(sibling, "call", f"{__name__}:receipt_in_sibling", org, key)
        assert made["replayed"] is False
        replay = DbReceiptStore().put(Receipt(
            receipt_id="rcpt_other", org_id=org, project_id="p", provider="servicenow",
            action="propose_cr", dedupe_key=key, effect_kind="itsm.servicenow.cr_create",
            status="completed", provider_ref="CHG0000001", payload_hash="h"))
        assert replay.replayed is True and replay.receipt_id == made["receipt_id"]
        assert ask(sibling, "call", f"{__name__}:link_in_sibling", org, changeset)
    adapter = DbServiceNowChangeAdapter(ServiceNowConfig(
        org_id=org, project_id="p", instance_url="https://acme.service-now.com",
        credential=CredentialConfig(token="t")))
    link = adapter.get_link(org, changeset)
    assert link is not None and link.sys_id == f"sys_{changeset}", "the link a sibling made"
    assert adapter._find_link(org, sys_id=f"sys_{changeset}").changeset_id == changeset


# ── review round 7 ──────────────────────────────────────────────────────────────────────────────

def test_another_project_of_the_org_never_finds_or_takes_a_link(engine):
    import pytest as _pytest

    from boss_engine.connectors.itsm_enterprise import (
        ChangeRequestLink,
        CredentialConfig,
        DbServiceNowChangeAdapter,
        ServiceNowConfig,
        TenantScopeError,
    )

    org = f"org_{uuid.uuid4().hex[:6]}"

    def adapter(project):
        return DbServiceNowChangeAdapter(ServiceNowConfig(
            org_id=org, project_id=project, instance_url="https://acme.service-now.com",
            credential=CredentialConfig(token="t")))

    a, b = adapter("proj_a"), adapter("proj_b")
    link = ChangeRequestLink(changeset_id="cs_1", org_id=org, project_id="proj_a", sys_id="sys_1",
                             cr_number="CHG0000001", cr_state="New", boss_state="proposed",
                             decision_state="pending", target_environment="production",
                             risk_level="low", rollback_plan="revert")
    a.register_link(link)
    assert a.get_link(org, "cs_1") is not None
    assert b.get_link(org, "cs_1") is None, "project B never finds project A's change"
    assert b._find_link(org, sys_id="sys_1") is None, "nor by its CR's sys_id (approval webhook)"
    with _pytest.raises(TenantScopeError):
        b.register_link(link)                     # nor writes it


def test_the_ledger_keeps_the_newest_receipts(engine, monkeypatch):
    from boss_engine.services import element_select

    monkeypatch.setattr(element_select, "_KEEP_RECEIPTS", 3)
    scope = f"test-{uuid.uuid4().hex[:6]}"
    changes = [f"Change number {i}" for i in range(6)]
    for change in changes:
        apply_in_sibling(engine, scope, change)       # in this process: the same ledger code
    from boss_engine import shared_state

    state = shared_state.get(f"element_select:{scope}")
    kept = sorted(state["receipts"], key=lambda k: state["order"][k])
    assert len(kept) == 3
    assert [state["receipts"][k]["change"] for k in kept] == changes[-3:], "the newest three"
    element_select.SharedElementSelectService(scope).reset()
