"""Fuzzy screening sanity (G12): an exact name scores 1.0 and tops the list, a near-miss
scores high but below exact, an unrelated name scores lower still, order is best-first and
stable, and the threshold is honoured."""
from __future__ import annotations

import pytest

from boss_engine.connectors.packs import create_connector
from boss_engine.connectors.packs.mocks.screening import (
    DEFAULT_THRESHOLD,
    FLOOR,
    normalise,
    similarity,
)


@pytest.fixture()
def screening():
    return create_connector("mock_screening", seed=7)


def test_an_exact_name_scores_exactly_one(screening):
    entry = screening.call("list_watchlist")[0]
    matches = screening.call("screen_name", name=entry["name"])
    assert matches, "an exact watchlist name must match"
    top = matches[0]
    assert top["score"] == 1.0
    assert top["matched_name"] == entry["name"]


def test_case_and_punctuation_do_not_cost_an_exact_match(screening):
    entry = screening.call("list_watchlist")[0]
    shouted = entry["name"].upper().replace(" ", ",  ")
    assert screening.call("screen_name", name=shouted)[0]["score"] == 1.0


def test_a_near_miss_scores_between_unrelated_and_exact():
    exact = similarity("Avery Testerman", "Avery Testerman")
    typo = similarity("Avery Testermann", "Avery Testerman")       # one letter off
    swapped = similarity("Testerman Avery", "Avery Testerman")     # same tokens, other order
    unrelated = similarity("Zephyr Mockworth", "Avery Testerman")
    assert exact == 1.0
    assert 0.9 < typo < 1.0                     # a one-letter typo is a strong near-miss
    assert unrelated < typo
    assert unrelated < swapped < 1.0
    assert swapped >= 0.6                       # full token overlap keeps a reordered name alive


def test_matches_come_best_first_and_respect_the_threshold(screening):
    entry = screening.call("list_watchlist")[0]
    loose = screening.call("screen_name", name=entry["name"], threshold=0.35)
    scores = [m["score"] for m in loose]
    assert scores == sorted(scores, reverse=True)
    assert all(s >= 0.35 for s in scores)
    tight = screening.call("screen_name", name=entry["name"], threshold=0.99)
    assert {m["entry_id"] for m in tight} <= {m["entry_id"] for m in loose}
    assert all(m["score"] >= 0.99 for m in tight)


def test_an_unrelated_name_finds_nothing_at_the_default_threshold(screening):
    # A name sharing no token with any synthetic watchlist entry.
    matches = screening.call("screen_name", name="Qwxzlbrt Vmnprdk",
                             threshold=DEFAULT_THRESHOLD)
    assert matches == []


def test_the_floor_holds_even_when_a_caller_asks_for_everything(screening):
    matches = screening.call("screen_name", name="Avery Testerman", threshold=0.0)
    assert all(m["score"] >= FLOOR for m in matches)


def test_aliases_match_too(screening):
    entry = next(e for e in screening.call("list_watchlist") if e["aliases"])
    matches = screening.call("screen_name", name=entry["aliases"][0], threshold=0.5)
    assert entry["id"] in {m["entry_id"] for m in matches}


def test_empty_and_whitespace_names_match_nothing(screening):
    assert screening.call("screen_name", name="") == []
    assert screening.call("screen_name", name="   ") == []
    assert similarity("", "Avery Testerman") == 0.0


def test_normalise_strips_case_and_punctuation():
    assert normalise("  O'Brien-Testerman,  JR. ") == "o brien testerman jr"
