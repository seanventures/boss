"""Operation Vigil S5: customer impact (impact.py) — tickets match a problem on time AND
(service/component/label/CI, region, or the error signature of its log templates); scores keep
their reasons; only keys, titles and reasons are stored; unmatched spikes; the optional embedding
similarity; ServiceNow rows. No database, no network."""
from __future__ import annotations

import json

from boss_engine.vigil import impact as im
from boss_engine.vigil.settings import VigilSettings

T = 1_765_000_000
H = 3600

SKILL = {"name": "demo", "investigate": {"tickets": {
    "services": {"checkout-api": {"components": ["Checkout"], "keywords": ["payment page"]}},
    "regions": {"eu-central-1": ["Frankfurt"]}}}}
PROBLEM = {"id": "p1", "start": T, "end": T + 40 * 60, "services": ["checkout-api"],
           "regions": ["eu-central-1"], "title": "checkout-api: 5xx up in eu-central-1"}
TEMPLATES = {"p1": [{"template": "upstream connection reset by peer while reading <*> from <*>"}]}


def _ctx(tickets, **settings):
    st = VigilSettings.from_dict({"impact": settings} if settings else {})
    return {"scope": {"health_model": {"skills": [SKILL]}, "settings": st.to_dict()},
            "settings": st, "templates": TEMPLATES,
            "sources": [lambda ctx, lo, hi: [t for t in tickets if lo <= t.created_at <= hi]]}


def test_a_ticket_needs_time_and_a_shared_dimension():
    m = im.mapping_of([SKILL])
    phrases = im.signature_phrases(TEMPLATES["p1"])
    late = im.Ticket("SUP-9", "Checkout broken", T + 30 * H, components=["Checkout"])
    assert im.score_ticket(late, PROBLEM, m, phrases, 24 * H) is None          # too late
    unrelated = im.Ticket("SUP-8", "Invoice email typo", T + H)
    assert im.score_ticket(unrelated, PROBLEM, m, phrases, 24 * H) is None      # nothing shared
    comp = im.Ticket("SUP-1", "Cannot pay", T + 10 * 60, components=["Checkout"])
    got = im.score_ticket(comp, PROBLEM, m, phrases, 24 * H)
    assert got and got["reasons"][0] == "component checkout is checkout-api"
    assert "opened during the problem" in got["reasons"]


def test_region_aliases_and_the_error_signature_match():
    m = im.mapping_of([SKILL])
    phrases = im.signature_phrases(TEMPLATES["p1"])
    assert phrases == ["upstream connection reset peer reading"]
    t = im.Ticket("SUP-2", "Users in Frankfurt see 'connection reset'", T + 2 * H)
    got = im.score_ticket(t, PROBLEM, m, phrases, 24 * H)
    assert got is not None
    assert "region eu-central-1 (frankfurt)" in got["reasons"]
    assert "error signature 'connection reset'" in got["reasons"]
    assert "opened 1 h after it ended" in got["reasons"]


def test_match_problems_scores_stores_only_keys_titles_reasons_and_reports_spikes():
    tickets = [
        im.Ticket("SUP-101", "Checkout fails: connection reset", T + 5 * 60, provider="fake",
                  components=["Checkout"], text="Customer Northwind: card page errors",
                  customer="Northwind"),
        im.Ticket("SUP-102", "Payment page shows connection reset", T + 20 * 60,
                  provider="fake", text="Customer Contoso reports it", customer="Contoso"),
    ] + [im.Ticket(f"SUP-{200 + i}", "Password reset email missing", T + 3 * H + i * 60,
                   provider="fake") for i in range(6)]
    got = im.match_problems([PROBLEM], (T - 24 * H, T + 6 * H), _ctx(tickets))
    keys = [r["key"] for r in got["by_problem"]["p1"]]
    assert keys == ["SUP-101", "SUP-102"]
    assert got["matched"] == 2 and got["seen"] == 8
    blob = json.dumps(got)
    assert "Northwind" not in blob and "Contoso" not in blob and "card page" not in blob
    assert set(got["tickets"][0]) == {"key", "title", "provider", "url", "created_at", "score",
                                      "reasons", "problem_id"}
    assert got["unmatched_spikes"] and got["unmatched_spikes"][0]["count"] == 6
    assert "password" in got["unmatched_spikes"][0]["common_words"]


def test_a_failing_source_is_named_not_fatal():
    def broken(ctx, lo, hi):
        raise RuntimeError("401 from the tracker")

    ctx = _ctx([])
    ctx["sources"] = [broken]
    got = im.match_problems([PROBLEM], (T, T + H), ctx)
    assert got["matched"] == 0 and "401" in got["notes"][0]


def test_embedding_similarity_is_off_by_default_and_adds_a_reason_when_on():
    t = im.Ticket("SUP-3", "Checkout broken in Frankfurt", T + 600, components=["Checkout"])
    calls = []

    def embed(texts):
        calls.append(len(texts))
        return [[1.0, 0.0] for _ in texts]

    off = _ctx([t])
    off["embed"] = embed
    assert "similar text" not in json.dumps(im.match_problems([PROBLEM], (T, T + H), off))
    assert calls == []
    on = _ctx([t], embedding_similarity=True)
    on["embed"] = embed
    got = im.match_problems([PROBLEM], (T, T + H), on)
    assert calls == [2] and got["embedding_similarity"]
    assert any(r.startswith("similar text") for r in got["by_problem"]["p1"][0]["reasons"])


def test_servicenow_rows_become_tickets_with_their_ci_and_location():
    rows = [{"number": "INC0012", "short_description": "Checkout errors",
             "opened_at": "2025-12-06 05:20:00",
             "cmdb_ci": {"display_value": "checkout-prod"}, "category": "software",
             "location": {"display_value": "Frankfurt"}, "description": "body"}]
    t = im.servicenow_rows(rows)[0]
    assert (t.key, t.ci, t.region, t.provider) == ("INC0012", ["checkout-prod"], "Frankfurt",
                                                   "servicenow")
    skill = {"investigate": {"tickets": {"services": {"checkout-api": {"ci": ["checkout-prod"]}}}}}
    p = {**PROBLEM, "start": t.created_at - 60, "end": t.created_at + 60}
    got = im.score_ticket(t, p, im.mapping_of([skill]), [], 24 * H)
    assert got and got["reasons"][0] == "CMDB CI checkout-prod is checkout-api"


def test_match_without_a_matcher_says_so(monkeypatch):
    monkeypatch.setattr(im, "MATCHER", None)
    assert im.match([PROBLEM], (T, T + H))["note"] == "ticket matching is not connected"
