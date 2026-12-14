"""The built-in sample task (BOSSAPP-1689), without a database: its workflow steps are the
catalogue's own, its words are generic (no service or customer names), its groups are never
restricted, and the doc shows the same definition."""
from __future__ import annotations

import json
import re
from pathlib import Path

from boss_engine.vigil import catalogue, regions, sample
from boss_engine.vigil.demo.fleet import SERVICES

DOC = Path(__file__).resolve().parents[3] / sample.DOC


def test_the_steps_are_the_catalogue_workflows_own():
    entry = catalogue.entry(lambda i, c, _in, nxt=None: {"id": i, "capability": c}, lambda _k: {})
    assert [s["id"] for s in sample.workflow()["steps"]] == [s["id"] for s in entry["steps"]]
    assert sample.workflow()["key"] == catalogue.KEY


def test_the_sample_never_names_a_service_and_never_a_restricted_group():
    text = json.dumps(sample.describe()) + DOC.read_text()
    for name in SERVICES:
        assert name not in text, name
    restricted = {f["name"] for f in regions.SAMPLE_FLEETS if f["restricted"]}
    assert not restricted & set(sample.SAMPLE_GROUPS)


def test_the_doc_shows_the_same_definition():
    block = re.search(r"```json\n(.*?)\n```", DOC.read_text(), re.S).group(1)
    assert json.loads(block) == sample.DEFINITION
