"""A PACK CARD'S DOOR INTO SAMPLE SETUP (wireframe parity 2026-12-08, samples A5/G3).

The Library card's "Set up the sample project" and the Add confirm's "…instead" open the sample
project a pack has. The link is kept in ONE place, the samples catalogue (Sample.pack), and the
pack listing reads it (sample_for_pack); no second map in the console.
"""
from __future__ import annotations

from boss_engine.services.sample_projects import GATEWAY, SAMPLES, sample_for_pack
from boss_engine.services.workflow_marketplace import SHIPPED_PACKS


def test_each_pack_with_a_sample_project_names_it():
    assert sample_for_pack("api-gateway-onboarding") == GATEWAY == "api-partner-onboarding"
    assert sample_for_pack("banking-aml") == "aml"
    assert sample_for_pack("banking-dq") == "data-quality"
    for none in ("sre-helpdesk", "banking-regulatory", "everyday-team-workflows", "", None):
        assert sample_for_pack(none) is None


def test_every_samples_pack_is_a_shipped_pack_and_none_is_claimed_twice():
    packs = [s.pack for s in SAMPLES.values() if s.pack]
    assert set(packs) <= set(SHIPPED_PACKS)
    assert len(packs) == len(set(packs))
