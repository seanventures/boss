"""Phase 3 obligations: the scripted parser, the diff and the synthetic rulebook (no database, no
network, no model)."""
from __future__ import annotations

import pytest

from boss_engine.services import regulatory
from boss_engine.services.regulatory import refine, synthetic
from boss_engine.services.regulatory.model import ObligationRefused, version_key
from boss_engine.services.regulatory.parse import classify, data_classes_of, parse_date


def _parsed(version, fmt):
    return regulatory.parse_rulebook(synthetic.rulebook_bytes(version, fmt), f"rb.{fmt}")


def _dicts(parsed):
    return [o.as_dict() for o in parsed.obligations]


@pytest.mark.parametrize("fmt", ["pdf", "html", "text"])
def test_each_format_reads_the_same_obligations(fmt):
    p = _parsed("1.0", fmt)
    assert p.version == "1.0" and p.source_format == fmt
    assert p.title == synthetic.TITLE and p.regulator == synthetic.REGULATOR
    assert p.effective_date == "2026-01-01"
    assert [o.key for o in p.obligations] == ["1.1", "1.2", "2.1", "2.2", "3.1", "3.2", "3.3"]
    assert len(p.source_sha256) == 64


def test_formats_agree_on_the_content_of_every_obligation():
    base = [{k: v for k, v in o.items() if k != "page"} for o in _dicts(_parsed("2.0", "text"))]
    for fmt in ("pdf", "html"):
        assert [{k: v for k, v in o.items() if k != "page"} for o in _dicts(_parsed("2.0", fmt))] == base


def test_fields_are_read_from_the_text():
    by = {o.key: o for o in _parsed("1.0", "pdf").obligations}
    assert by["2.1"].type == "requirement" and by["2.1"].applies_to == ["payment institutions"]
    assert by["2.2"].type == "prohibition"
    assert by["3.2"].type == "permission" and by["3.2"].data_classes == ["transaction_data"]
    assert by["3.3"].type == "recommendation" and "records" in by["3.3"].data_classes
    assert by["3.1"].data_classes == ["personal_data"] and by["3.1"].applies_to == ["licensed firm"]
    assert by["1.1"].effective_date == "2026-01-01" and by["1.1"].status == "in_force"


@pytest.mark.parametrize("fmt", ["pdf", "html", "text"])
def test_v1_to_v2_diff_is_one_added_one_changed_one_removed(fmt):
    d = regulatory.diff_obligation_sets(_dicts(_parsed("1.0", fmt)), _dicts(_parsed("2.0", fmt)))
    assert [o["key"] for o in d["added"]] == synthetic.EXPECTED_DIFF["added"]
    assert [o["key"] for o in d["removed"]] == synthetic.EXPECTED_DIFF["removed"]
    assert [c["key"] for c in d["changed"]] == synthetic.EXPECTED_DIFF["changed"]
    assert d["changed"][0]["fields"] == ["text"]
    assert "24 hours" in d["changed"][0]["after"]["text"] and "72 hours" in d["changed"][0]["before"]["text"]
    assert d["summary"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 5}


def test_a_new_rulebook_date_alone_is_not_a_change():
    same = _dicts(_parsed("1.0", "text"))
    moved = [{**o, "effective_date": "2030-01-01"} for o in same]
    assert regulatory.diff_obligation_sets(same, moved)["summary"]["changed"] == 0


def test_a_renumbered_obligation_is_changed_not_added_and_removed():
    a = [{"key": "1.1", "text": "A firm must keep records.", "type": "requirement"}]
    b = [{"key": "1.2", "text": "A firm  must keep records.", "type": "requirement"}]
    d = regulatory.diff_obligation_sets(a, b)
    assert d["summary"] == {"added": 0, "removed": 0, "changed": 1, "unchanged": 0}
    assert d["changed"][0]["fields"] == ["key"]


def test_withdrawn_explicit_dates_and_draft_status():
    text = "\n".join([
        "Title of a Rulebook", "Version: 3", "Effective: 1 March 2027", "Status: draft", "",
        "1. Scope", "1.1 A firm must act with effect from 2028-02-01.", "1.2 [Withdrawn]", ""])
    p = regulatory.parse_rulebook(text.encode(), "x.txt")
    a, b = p.obligations
    assert a.effective_date == "2028-02-01" and a.effective_explicit and a.status == "draft"
    assert b.status == "withdrawn" and b.effective_date == "2027-03-01"


def test_unnumbered_html_paragraphs_get_section_keys():
    html = ("<html><head><title>Plain Book</title><meta name='rulebook-version' content='1'></head><body>"
            "<h2>Safety</h2><p>A firm must test backups.</p><p>Nothing to see.</p>"
            "<p>A firm must not share keys.</p></body></html>")
    p = regulatory.parse_rulebook(html.encode(), "plain.html")
    assert [o.key for o in p.obligations] == ["safety#1", "safety#2"] and p.title == "Plain Book"
    assert p.skipped


def test_refusals_are_in_words():
    with pytest.raises(ObligationRefused, match="No version"):
        regulatory.parse_rulebook(b"Some Title\n1. A\n1.1 A firm must act.\n", "x.txt")
    with pytest.raises(ObligationRefused, match="No obligation"):
        regulatory.parse_rulebook(b"Some Title\nVersion: 1\n1. A\n1.1 Nothing here.\n", "x.txt")
    with pytest.raises(ObligationRefused, match="empty"):
        regulatory.parse_rulebook(b"", "x.txt")
    with pytest.raises(ObligationRefused):
        regulatory.parse_rulebook(b"\x00\x01\x02", "x.bin")


def test_version_argument_overrides_the_header():
    p = regulatory.parse_rulebook(synthetic.rulebook_bytes("1.0", "text"), "x.txt", version="9.9", title="T")
    assert p.version == "9.9" and p.title == "T"


def test_small_helpers():
    assert classify("X may not do Y") == "prohibition" and classify("nothing") is None
    assert parse_date("on 3 June 2027.") == "2027-06-03" and parse_date("2027-13-40") is None
    assert data_classes_of("Keep the password and the payment card number.") == ["authentication", "payment_data"]
    assert sorted(["10", "2", "2.1"], key=version_key) == ["2", "2.1", "10"]


def test_the_model_refiner_can_only_change_allowed_fields():
    p = _parsed("1.0", "text")
    before = [o.text for o in p.obligations]

    def ask(prompt):
        assert "Never change the text" in prompt
        return ('noise {"1.1": {"type": "recommendation", "text": "HACKED", "data_classes": ["records", "bogus"]},'
                ' "2.1": {"type": "not-a-type", "applies_to": ["payment institution", "martians"]}}')

    out = refine.make_refiner(ask)(p.obligations)
    by = {o.key: o for o in out}
    assert by["1.1"].type == "recommendation" and by["1.1"].data_classes == ["records"]
    assert by["2.1"].type == "requirement" and by["2.1"].applies_to == ["payment institution"]
    assert [o.text for o in out] == before


def test_synthetic_data_is_marked_and_has_no_real_names():
    text = synthetic.rulebook_text("1.0") + synthetic.rulebook_text("2.0")
    assert "SYNTHETIC" in text and "synthetic" in synthetic.REGULATOR
    with pytest.raises(ValueError):
        synthetic.rulebook_bytes("3.0")
