"""Screening of a case's parties: scored hits, audited dispositions by a person, the guards the
decision flow reads (SPEC §6.1, AT-13, AT-14, AT-05 for agents)."""
from __future__ import annotations

import pytest

from _case_investigator_support import (ADMIN, AGENT, INVESTIGATOR, MLRO, FixedProvider,
                                        world)
from case_investigator import Refused


def _subject_name(facts, case):
    return facts.customer(case.subject_customer_ids[0]).display_name


def test_the_synthetic_pep_subject_is_a_scored_pep_hit_on_the_phase1_mock():
    facts, case, inv, audit = world()
    view = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR, include_linked=False)
    name = _subject_name(facts, case)
    pep = [h for h in view["hits"] if h["list_name"] == "pep" and h["subject_name"] == name]
    assert pep and pep[0]["match_score"] == 100 and pep[0]["strength"] == "hit"
    assert all(h["disposition"] == "unreviewed" for h in view["hits"] + view["weak_hits"])
    # The mock offers no adverse-media list: recorded, never read as "no hits".
    assert view["request"]["lists_not_covered"] == ["adverse_media"]
    assert view["request"]["provider"] == "mock_screening"
    assert len(view["request"]["response_sha256"]) == 64
    ev = [e for e in audit.events if e["action"] == "screening.requested"]
    assert len(ev) == 1 and ev[0]["actor"] == "user:investigator-1"


def test_linked_parties_are_screened_at_the_configured_depth():
    _facts, case, inv, _audit = world()
    none = inv.screening.subjects(case.case_id, include_linked=False)
    one = inv.screening.subjects(case.case_id)
    assert [s["kind"] for s in none] == ["customer"]
    assert len(one) > 1 and {s["kind"] for s in one[1:]} == {"counterparty"}
    assert all(s["depth"] <= 1 for s in one)
    with pytest.raises(Refused) as e:
        inv.screening.subjects(case.case_id, depth=3)
    assert e.value.status == 422


def test_scores_band_into_hits_weak_hits_and_dropped():
    facts, case, _inv, _audit = world()
    name = _subject_name(facts, case)
    provider = FixedProvider({name: [("wl_a", "SANCTIONS-EX", "A", 0.92),
                                     ("wl_b", "PEP-EX", "B", 0.80),
                                     ("wl_c", "PEP-EX", "C", 0.79),
                                     ("wl_d", "SANCTIONS-EX", "D", 0.60),
                                     ("wl_e", "SANCTIONS-EX", "E", 0.59)]})
    facts, case, inv, _audit = world(provider=provider)
    view = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR, include_linked=False)
    assert [(h["provider_record_id"], h["match_score"]) for h in view["hits"]] == \
        [("wl_a", 92), ("wl_b", 80)]
    assert sorted(h["provider_record_id"] for h in view["weak_hits"]) == ["wl_c", "wl_d"]
    assert view["guard"]["blockers"] == ["4 screening hits need a disposition"]


def _two_hit_world(notify=None):
    facts, case, _inv, _audit = world()
    name = _subject_name(facts, case)
    provider = FixedProvider({name: [("wl_s", "SANCTIONS-EX", "Sanctioned Party", 0.95),
                                     ("wl_p", "PEP-EX", name, 1.0)]})
    return world(provider=provider, notify=notify)


def test_at13_two_unreviewed_hits_block_a_proposal():
    _facts, case, inv, _audit = _two_hit_world()
    view = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR, include_linked=False)
    guard = view["guard"]
    assert guard["can_propose"] is False
    assert guard["blockers"] == ["2 screening hits need a disposition"]
    for h in view["hits"]:
        inv.screening.disposition(h["hit_id"], actor=INVESTIGATOR, disposition="false_match",
                                  reason="date of birth and country differ")
    assert inv.screening.proposal_guard(case.case_id)["can_propose"] is True


def test_a_disposition_needs_a_known_value_and_a_reason_and_is_audited():
    _facts, case, inv, audit = _two_hit_world()
    hit = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR,
                                    include_linked=False)["hits"][0]
    for disposition, reason, code in (("maybe", "a reason", "bad_disposition"),
                                      ("false_match", "  ", "reason_required")):
        with pytest.raises(Refused) as e:
            inv.screening.disposition(hit["hit_id"], actor=INVESTIGATOR,
                                      disposition=disposition, reason=reason)
        assert (e.value.status, e.value.code) == (422, code)
    out = inv.screening.disposition(hit["hit_id"], actor=INVESTIGATOR, disposition="possible",
                                    reason="name matches, no date of birth on the record")
    assert out["disposition"] == "possible" and out["dispositioned_by"] == "user:investigator-1"
    ev = [e for e in audit.events if e["action"] == "screening.hit_dispositioned"]
    assert len(ev) == 1
    assert ev[0]["before"]["disposition"] == "unreviewed"
    assert ev[0]["after"]["disposition"] == "possible"
    assert ev[0]["reason"] == "name matches, no date of birth on the record"
    assert audit.verify_chain() is None


@pytest.mark.parametrize("actor", [AGENT, ADMIN], ids=["agent", "admin"])
def test_an_agent_or_an_admin_cannot_disposition_or_screen(actor):
    _facts, case, inv, audit = _two_hit_world()
    hit = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR,
                                    include_linked=False)["hits"][0]
    with pytest.raises(Refused) as e:
        inv.screening.disposition(hit["hit_id"], actor=actor, disposition="false_match",
                                  reason="looks fine")
    assert e.value.status == 403
    with pytest.raises(Refused) as e:
        inv.screening.screen_case(case.case_id, actor=actor)
    assert e.value.status == 403
    denied = [e for e in audit.events if e["action"] == "auth.denied"]
    assert [d["actor"] for d in denied] == [actor.label, actor.label]
    assert inv.store.hit(hit["hit_id"])["disposition"] == "unreviewed"


def test_at14_a_sanctions_true_match_limits_the_outcomes_and_tells_the_mlro():
    sent = []
    _facts, case, inv, _audit = _two_hit_world(notify=lambda role, p: sent.append((role, p)))
    hits = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR,
                                     include_linked=False)["hits"]
    by_list = {h["list_name"]: h for h in hits}
    inv.screening.disposition(by_list["pep"]["hit_id"], actor=INVESTIGATOR,
                              disposition="true_match", reason="domestic PEP, confirmed")
    assert sent == []
    inv.screening.disposition(by_list["sanctions"]["hit_id"], actor=INVESTIGATOR,
                              disposition="true_match", reason="all identifiers match")
    guard = inv.screening.proposal_guard(case.case_id)
    assert guard["can_propose"] is True
    assert set(guard["allowed_outcomes"]) == {"sar_filed", "str_filed", "exit_relationship"}
    assert "no_action" not in guard["allowed_outcomes"]
    assert "false_positive" not in guard["allowed_outcomes"]
    assert sent == [("mlro", {"kind": "screening.sanctions_true_match",
                              "case_id": case.case_id,
                              "hit_id": by_list["sanctions"]["hit_id"]})]


def test_rescreening_carries_dispositions_over_by_provider_record():
    _facts, case, inv, _audit = _two_hit_world()
    first = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR,
                                      include_linked=False)["hits"]
    pep = next(h for h in first if h["list_name"] == "pep")
    inv.screening.disposition(pep["hit_id"], actor=MLRO, disposition="true_match",
                              reason="domestic PEP")
    second = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR, include_linked=False)
    again = {h["provider_record_id"]: h for h in second["hits"]}
    assert again["wl_p"]["disposition"] == "true_match"
    assert again["wl_p"]["carried_from_hit_id"] == pep["hit_id"]
    assert again["wl_s"]["disposition"] == "unreviewed"
    assert second["guard"]["blockers"] == ["1 screening hit needs a disposition"]
    with pytest.raises(Refused) as e:
        inv.screening.disposition(pep["hit_id"], actor=INVESTIGATOR, disposition="false_match",
                                  reason="changed my mind")
    assert e.value.code == "superseded"


def test_a_person_without_a_case_role_cannot_see_the_screening():
    _facts, case, inv, _audit = _two_hit_world()
    with pytest.raises(Refused) as e:
        inv.screening.view(case.case_id, actor=ADMIN)
    assert e.value.status == 404


class _Machine:
    def __init__(self):
        self.guards = {}

    def add_guard(self, action, fn):
        self.guards.setdefault(action, []).append(fn)


def _ctx(actor_id, **payload):
    from types import SimpleNamespace

    return SimpleNamespace(actor=SimpleNamespace(id=actor_id), payload=payload)


def test_the_guards_case_core_registers_refuse_with_the_spec_words(monkeypatch):
    from _case_investigator_support import quiet_ledger, scripted_model
    from case_investigator.integration import attach

    quiet_ledger(monkeypatch)
    facts, case, _inv, _audit = world()
    name = _subject_name(facts, case)
    provider = FixedProvider({name: [("wl_s", "SANCTIONS-EX", "Sanctioned Party", 0.95),
                                     ("wl_p", "PEP-EX", name, 1.0)]})
    facts, case, inv, _audit = world(provider=provider, model=scripted_model())
    machine = _Machine()
    attach(machine, inv)
    (propose,), (approve,) = machine.guards["propose"], machine.guards["approve"]
    hits = inv.screening.screen_case(case.case_id, actor=INVESTIGATOR,
                                     include_linked=False)["hits"]
    assert propose(case, _ctx("investigator-1", outcome="no_action")) == \
        "2 screening hits need a disposition"
    for h in hits:
        inv.screening.disposition(h["hit_id"], actor=INVESTIGATOR, disposition="true_match",
                                  reason="identifiers match")
    assert "sanctions true match" in propose(case, _ctx("investigator-1", outcome="no_action"))
    assert "narrative must be accepted" in propose(case, _ctx("investigator-1",
                                                              outcome="sar_filed"))
    n = inv.narrative.draft(case.case_id, actor=INVESTIGATOR)["narrative"]
    inv.narrative.accept(case.case_id, actor=INVESTIGATOR, version=n["version"])
    assert propose(case, _ctx("investigator-1", outcome="sar_filed")) is None
    assert approve(case, _ctx("investigator-1")) == \
        "You are the maker: a narrative editor counts as a maker"
    assert approve(case, _ctx("checker-1")) is None
