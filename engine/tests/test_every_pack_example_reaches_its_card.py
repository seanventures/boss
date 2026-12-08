"""EVERY PACK WORKFLOW BOSS SHIPS AN EXAMPLE FOR OFFERS "TRY EXAMPLE" (UI re-walk L-6).

The Library card's Try example starts a pack's workflow with its example brief, found by the
row's `brief_key`. GET …?view=marketplace said `brief_key: null` for every workflow of every
pack: the row read the key off the workflow dict, which never carries it (the catalogue entry
does). So API partner onboarding, a template of Onboard a config file, had no Try example.

The rule is one function (workflow_catalogue.brief_key_of) and the card row is built by one
function (workflow_marketplace.workflow_row); these tests hold both to every shipped pack.
"""
from __future__ import annotations

from boss_engine.services import workflow_catalogue as catalogue
from boss_engine.services import workflow_marketplace as market


def _rows(pack_id: str) -> list[dict]:
    shipped = market.SHIPPED_PACKS[pack_id]
    return [market.workflow_row(w)
            for w in market._shipped_workflows(None, "p", shipped, frozenset())]  # noqa: SLF001


def test_a_template_starts_with_its_standards_example():
    rows = _rows("api-gateway-onboarding")
    assert [r["key"] for r in rows] == ["api_gateway_onboarding"]
    assert rows[0]["brief_key"] == "onboard_config_file"
    assert catalogue.example_for(rows[0]["brief_key"])["directive"]


def test_every_shipped_pack_workflow_with_a_brief_names_it():
    named = 0
    for pack_id, shipped in market.SHIPPED_PACKS.items():
        if shipped.manifest:
            continue     # a data pack's workflows carry no BOSS brief
        for row in _rows(pack_id):
            assert row["brief_key"], (pack_id, row["key"])
            assert catalogue.example_for(row["brief_key"]), (pack_id, row["key"])
            named += 1
    assert named >= 7


def test_a_workflow_without_a_brief_says_none():
    assert catalogue.brief_key_of(None) is None
    assert catalogue.brief_key_of({"key": "not_a_catalogue_key"}) is None
    assert catalogue.brief_key_of({"key": "x", "brief_key": "onboard_config_file"}) == "onboard_config_file"


def test_every_knowledge_fix_lands_on_a_marked_place():
    """UI re-walk N-2: a locked card's Knowledge Graph link names the place its action is
    (`focus` → `?kg_focus=`); Knowledge Graph › Documents marks that place, or the link lands
    at the page's top with the action below the fold."""
    from pathlib import Path

    web = Path(__file__).resolve().parents[2] / "apps" / "web" / "app" / "knowledge"
    source = "\n".join(p.read_text(encoding="utf-8") for p in web.glob("*.tsx"))
    for pack_id, needs in market.KNOWLEDGE_NEEDS.items():
        for _key, _label, _detail, _action, focus in needs:
            assert f'data-focus-key="{focus}"' in source, (pack_id, focus)


def _unfilled(schema: dict, example: dict) -> list[str]:
    """Required start-form fields the example leaves blank (a pick counts as filled)."""
    picks = example.get("picks") or {}
    return [f for f in schema.get("required") or []
            if f not in picks and not (str(example.get(f) or "").strip()
                                       if not isinstance(example.get(f), list) else example[f])]


def test_every_example_fills_every_required_field_of_its_start_form():
    """UI re-walk 2 L-6 / M-1: API partner onboarding's Try example opened its form with
    Original file, Where the fixed file goes and Title empty. An example is keyed by its start
    form's own field names and carries a value for every field that form requires, so Try
    example can start as is; a project record (an incident) is a pick, never a made-up id."""
    checked = 0
    for entry in catalogue.CATALOGUE:
        key = catalogue.brief_key_of(entry)
        if not key:
            continue
        example = catalogue.example_for(key)
        schema = catalogue.input_schema_for(entry)
        assert not _unfilled(schema, example), (entry["key"], _unfilled(schema, example))
        assert set(example.get("picks") or {}) <= set(catalogue.EXAMPLE_PICKS), entry["key"]
        checked += 1
    for pack_id, shipped in market.SHIPPED_PACKS.items():
        if shipped.manifest:
            continue
        for w in market._shipped_workflows(None, "p", shipped, frozenset()):  # noqa: SLF001
            example = catalogue.example_for(market.workflow_row(w)["brief_key"])
            schema = w["spec"].get("input_schema") or {}
            assert not _unfilled(schema, example), (pack_id, w["key"], _unfilled(schema, example))
            checked += 1
    assert checked >= 30


def test_a_file_examples_original_file_comes_with_its_text():
    example = catalogue.example_for("onboard_config_file")
    assert example["start_from"] and example["target_path"] and example["title"]
    assert "tenant" in example["start_from_content"]


def test_an_incident_is_picked_never_invented():
    example = catalogue.example_for("incident_response")
    assert "incident_id" not in example
    assert example["picks"] == {"incident_id": "incident"}
