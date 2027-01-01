"""The deterministic mapper's scorer and the control library's parsers (Phase 3, mapping stream).

Pure functions on synthetic data: no database, no network, no model.
"""
from __future__ import annotations

import json
import re

import pytest

from boss_engine.services.regulatory.mapping import library, scoring, synthetic
from boss_engine.services.regulatory.mapping.model import (
    MappingError, normalize_control, normalize_obligation)


def test_the_synthetic_library_is_thirty_controls_across_five_areas():
    controls = synthetic.CONTROLS
    assert len(controls) == 30
    assert {c["domain"] for c in controls} == {"access", "change", "records", "monitoring", "third_party"}
    assert len({c["control_id"] for c in controls}) == 30
    for c in controls:
        assert normalize_control(c)["control_id"] == c["control_id"]
    assert {c["type"] for c in controls} == {"preventive", "detective"}


def test_each_synthetic_obligation_gets_its_expected_control_first():
    proposals = scoring.propose_controls(synthetic.OBLIGATIONS, synthetic.CONTROLS, top_k=3)
    best: dict[str, scoring.Proposal] = {}
    for p in proposals:
        if p.src not in best or p.score > best[p.src].score:
            best[p.src] = p
    for obligation in synthetic.OBLIGATIONS:
        assert obligation["id"] in best, obligation["id"]
        assert best[obligation["id"]].dst in obligation["expect_controls"], (
            obligation["id"], best[obligation["id"]].dst)


def test_a_proposal_says_why_and_is_reproducible():
    one = scoring.propose_controls(synthetic.OBLIGATIONS[:3], synthetic.CONTROLS)
    two = scoring.propose_controls(synthetic.OBLIGATIONS[:3], synthetic.CONTROLS)
    assert [p.as_dict() for p in one] == [p.as_dict() for p in two]
    top = one[0].as_dict()
    assert top["rationale"] and "lexical" in top["rationale"]
    assert 0 < top["confidence"] <= 1
    assert one[0].evidence["shared_terms"]


def test_retired_controls_are_never_proposed():
    controls = [dict(c) for c in synthetic.CONTROLS]
    for c in controls:
        if c["control_id"] == "ACC-01":
            c["status"] = "retired"
    controls = [{**c, "control_status": c.get("status")} for c in controls]
    proposals = scoring.propose_controls(synthetic.OBLIGATIONS[:1], controls)
    assert "ACC-01" not in {p.dst for p in proposals}


def test_nothing_matching_proposes_nothing():
    odd = [{"id": "X", "text": "Zebras must graze quietly on Tuesdays.", "section": "", "scope": None}]
    assert scoring.propose_controls(odd, synthetic.CONTROLS, min_score=0.15) == []


def test_a_confirmed_sibling_in_the_same_clause_raises_the_score():
    a, b = synthetic.OBLIGATIONS[5], dict(synthetic.OBLIGATIONS[5])
    b = {**b, "id": "SYN-OB-006b", "section": "7.1(b)", "text": "Customer transaction records must be kept."}
    a = {**a, "section": "7.1(a)"}
    base = {p.dst: p for p in scoring.propose_controls([b], synthetic.CONTROLS, top_k=5)}
    boosted = {p.dst: p for p in scoring.propose_controls(
        [b], synthetic.CONTROLS, top_k=5, confirmed=[(a["id"], "REC-01")], obligation_texts={a["id"]: a})}
    assert boosted["REC-01"].score > base["REC-01"].score
    assert boosted["REC-01"].graph > 0 and "already confirmed" in boosted["REC-01"].rationale
    assert boosted["REC-01"].score - base["REC-01"].score <= scoring.GRAPH_CAP + 1e-9


def _symbols():
    out = []
    for f in synthetic.CODE_FILES:
        out.append({"key": f"file:{f['path']}", "kind": "file", "name": f["path"], "path": f["path"]})
        for m in re.finditer(r"^def (\w+)", f["source"], re.M):
            out.append({"key": f"symbol:{f['path']}:{m.group(1)}", "kind": "symbol",
                        "name": f"symbol:{f['path']}:{m.group(1)}", "path": f["path"]})
    return out


def test_controls_find_the_code_that_implements_them():
    found = {}
    for p in scoring.propose_code(synthetic.CONTROLS, _symbols(), top_k=5):
        found.setdefault(p.src, []).append(p.dst)
    for control_id, expected in synthetic.EXPECT_CODE.items():
        assert set(expected) & set(found.get(control_id, [])), control_id


def test_a_neighbour_that_matches_lifts_a_symbol_but_never_makes_one():
    symbols = _symbols()
    control = [c for c in synthetic.CONTROLS if c["control_id"] == "ACC-06"]
    plain = {p.dst: p for p in scoring.propose_code(control, symbols, top_k=50, min_score=0.0)}
    edges = [("symbol:payments/release.py:release_payment",
              "symbol:payments/release.py:assert_creator_is_not_approver")]
    linked = {p.dst: p for p in scoring.propose_code(control, symbols, edges, top_k=50, min_score=0.0)}
    key = "symbol:payments/release.py:assert_creator_is_not_approver"
    assert linked[key].graph > 0 and linked[key].score >= plain[key].score
    # a symbol with no words in common gets nothing from its neighbours
    zero = [s for s in symbols if s["key"] not in plain]
    assert all(s["key"] not in linked for s in zero)


def test_words_fold_plurals_and_split_identifiers():
    assert scoring.words("Approvals of changes") == ["approval", "chang"]
    assert scoring.words("change") == scoring.words("changed") == scoring.words("changing")
    assert scoring.words("requireSecondFactor") == ["second", "factor"]
    assert scoring.words("revoke_access_on_leaver") == ["revok", "access", "leaver"]
    assert "c:access" in scoring.tokens("the user signs in with a password")


def test_normalize_control_refuses_bad_values_in_words():
    good = dict(synthetic.CONTROLS[0])
    assert normalize_control(good)["control_type"] == "preventive"
    for field, value in (("type", "maybe"), ("frequency", "sometimes"), ("control_id", "bad id!"),
                         ("data_class", "secret"), ("title", "")):
        with pytest.raises(MappingError) as info:
            normalize_control({**good, field: value})
        assert field.split("_")[0] in str(info.value) or "control_id" in str(info.value)


def test_an_obligation_is_a_plain_mapping_with_five_fields():
    ob = normalize_obligation({"id": "A1", "text": "Do it.", "extra": 1})
    assert set(ob) == {"id", "text", "section", "version", "scope"}
    with pytest.raises(MappingError):
        normalize_obligation({"id": "A1", "text": "  "})
    with pytest.raises(MappingError):
        normalize_obligation({"text": "no id"})


def test_csv_and_json_parse_to_the_same_controls():
    as_json = library.export_controls(synthetic.CONTROLS, "json")
    as_csv = library.export_controls(synthetic.CONTROLS, "csv")
    from_json = library.parse_controls(as_json, "json")
    from_csv = library.parse_controls(as_csv, "csv")
    assert len(from_json) == len(from_csv) == 30
    assert [normalize_control(r) for r in from_json] == [normalize_control(r) for r in from_csv]
    assert json.loads(as_json)["controls"][0]["control_id"] == "ACC-01"


def test_import_parsing_refuses_malformed_files():
    with pytest.raises(MappingError):
        library.parse_controls("{not json", "json")
    with pytest.raises(MappingError):
        library.parse_controls("title,description\nx,y\n", "csv")
    with pytest.raises(MappingError):
        library.parse_controls("[]", "xml")
    with pytest.raises(MappingError):
        library.parse_controls('{"a": 1}', "json")
