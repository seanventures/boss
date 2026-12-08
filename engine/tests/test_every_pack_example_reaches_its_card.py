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
