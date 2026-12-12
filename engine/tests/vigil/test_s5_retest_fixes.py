"""The #549 laptop re-test's defects, as unit tests (no database, no model).

P-2  validate_skill / skills.validate are TOTAL: any shape gets a refusal naming the field, never
     an exception (a draft's ``slis`` as a list crashed the finish 143 times).
P-3  the import normaliser never adds a field the schema does not have; the skill author uses the
     validator's (or root cause's) model, never an engine default.
P-4  the live check ends by its deadline: a source that hangs is a check that says it timed out.
P-5  the redactor removes PEOPLE's names, never a word inside a path, repo, service, label or
     code identifier; teams and on-call rotations are not people.
"""
from __future__ import annotations

import itertools
import random
import time
from types import SimpleNamespace

import pytest

from boss_engine.vigil import health_schema, redact
from boss_engine.vigil import skills as hs

# ── P-2: total validation ──────────────────────────────────────────────────────────────────────

SHAPES = [None, 0, 1.5, -3, True, "", "text", [], ["a"], [1, 2], [{"x": 1}], {}, {"a": 1},
          {"signal": 3}, {"signal": ["x"]}, {"availability": []}, {"healthy": "x"}, ("t",),
          {1: 2}, {"latency": [1]}, {"source": 5}, b"bytes", object()]
FIELDS = ["name", "services", "targets", "weights", "exclude_signals", "grades",
          "availability_cap", "slis", "planes", "depends_on", "outage", "maintenance",
          "investigate", "kind", "schema", "description"]


def test_validate_skill_refuses_every_shape_without_raising():
    for field, shape in itertools.product(FIELDS, SHAPES):
        got = health_schema.validate_skill({"name": "x", field: shape})
        assert isinstance(got, list), (field, shape)
    for shape in SHAPES:
        assert isinstance(health_schema.validate_skill(shape), list)


def test_slis_as_a_list_is_a_clear_refusal():
    got = health_schema.validate_skill({"name": "edge", "slis": [
        {"component": "availability", "signal": "ok_ratio"}]})
    assert any(p.startswith("slis: an object") and "not a list" in p for p in got), got


def test_skills_validate_is_total_under_fuzz():
    rng = random.Random(549)
    inv_fields = ["repos", "logs", "hosts", "runbooks", "owners", "tickets", "alternates"]
    for _ in range(600):
        doc = {"kind": "health_model", "schema": "vigil.health_model/v1", "name": "edge"}
        for f in rng.sample(FIELDS, rng.randint(1, 6)):
            doc[f] = rng.choice(SHAPES)
        if rng.random() < 0.5:
            doc["investigate"] = {f: rng.choice(SHAPES) for f in rng.sample(inv_fields, 3)}
        got = hs.validate(doc)
        assert isinstance(got, list)
        assert isinstance(hs.substance_problems(hs.normalise(doc)), list)
    for whole in SHAPES:
        assert isinstance(hs.validate(whole), list)


def test_the_demo_skill_still_validates():
    doc = hs.normalise(hs.parse(hs.demo_skill_text()))
    assert hs.validate(doc) == [] and hs.substance_problems(doc) == []


# ── P-3: the normaliser never adds fields; the author's model ──────────────────────────────────

def _answer(yaml_text: str):
    from boss_engine.vigil.agents import Answer

    return Answer(fields={"skill_yaml": yaml_text, "notes": "n"}, outcome="done", reason="",
                  engine="scripted", model="m", agent_run_id="arun_x")


def test_an_agent_cannot_add_fields_the_schema_does_not_have():
    given = hs.normalise(hs.parse(hs.demo_skill_text()))
    added = hs.dump(given) + "org: example-org\nowner_team: edge\n"
    doc, _review = hs.review_of(_answer(added.replace("investigate:\n",
                                                      "investigate:\n  pager: x\n", 1)), given)
    assert "org" not in doc and "owner_team" not in doc
    assert "pager" not in (doc.get("investigate") or {})
    assert hs.validate(hs.normalise(doc)) == []


def test_a_field_the_person_wrote_stays_so_validation_names_it():
    given = {**hs.normalise(hs.parse(hs.demo_skill_text())), "org": "mine"}
    doc, _ = hs.review_of(_answer(hs.dump(given)), given)
    assert doc.get("org") == "mine"
    assert any("unknown fields" in p for p in hs.validate(hs.normalise(doc)))


def test_the_skill_author_uses_the_validator_model_else_root_causes(monkeypatch):
    from boss_engine.vigil import settings_store

    def settings(v_model, rc_engine="claude_code", rc_model="claude-sonnet-5"):
        return SimpleNamespace(validator=SimpleNamespace(engine="claude_code", model=v_model),
                               root_cause=SimpleNamespace(engine=rc_engine, model=rc_model))

    monkeypatch.setattr(settings_store, "get_org", lambda c, o: {"settings": {}})
    for v_model, rc_engine, want in (("claude-haiku-5", "claude_code", "claude-haiku-5"),
                                     ("", "claude_code", "claude-sonnet-5"),
                                     ("", "codex", "")):
        monkeypatch.setattr(settings_store, "to_settings",
                            lambda s, v=v_model, e=rc_engine: settings(v, e))
        assert hs._author_engine(None, "org") == ("claude_code", want)


def test_the_author_is_told_the_exact_schema_with_an_example():
    ask = hs.SKILL_ASK.format(brief="Draft it.", schema=hs.SCHEMA_GUIDE)
    assert "never a list" in ask and "EXAMPLE:" in ask and "{brief}" not in ask
    fix = hs.SKILL_FIX_ASK.format(problems="- slis: an object", yaml="slis: []",
                                  schema=hs.SCHEMA_GUIDE)
    assert "slis: an object" in fix and "Do not add fields" in fix


# ── P-4: the live check is bounded ─────────────────────────────────────────────────────────────

class _Hanging:
    name = "slow"

    def __init__(self, delay: float):
        self.delay = delay

    def query_range(self, *a, **k):
        time.sleep(self.delay)
        return []


def test_a_hanging_source_ends_the_live_check_by_its_deadline():
    doc = {"slis": {"availability": {"signal": "ok", "query": "up"},
                    "latency": {"signal": "p95", "query": "p95"}},
           "targets": {"availability": 0.99}}
    t0 = time.monotonic()
    got = hs.validate_live(None, None, "org", doc, source_id="src", source=_Hanging(5.0),
                           deadline_s=0.5)
    took = time.monotonic() - t0
    assert took < 2.0, took
    assert got["ok"] is False
    notes = [c["note"] for c in got["checks"]]
    assert any("timed out" in n for n in notes) and any("not checked" in n for n in notes), notes


def test_a_malformed_skill_never_crashes_the_live_check():
    got = hs.validate_live(None, None, "org", {"slis": ["x"], "targets": [1]},
                           source_id="src", source=_Hanging(0), deadline_s=1)
    assert got["checks"] == [] and got["ok"] is False


# ── P-5: the redactor keeps identifiers ───────────────────────────────────────────────────────

DEMO_RCA = ("nginx-edge release r2026.12 introduced a worker-process memory leak; it rolled out "
            "na-east-1 → eu-west-1 → ap-south-1 → sa-east-1. Roll back example-org/edge to "
            "r2026.11 and check edge/nginx.conf (worker_connections). Engage Edge via "
            "#edge-oncall; it reduced edge request-handling. Alex Rivera reported it first; "
            "Dana Lee owns the service.")


def test_root_cause_text_keeps_paths_repos_and_services():
    skills = [{"investigate": {"owners": [{"team": "Edge", "oncall": "#edge-oncall",
                                           "name": "Dana Lee"}]}}]
    names = redact.skill_names(skills)
    assert names == ["Dana Lee"]                        # a team or rotation is not a person
    hashes = redact.name_hashes(names + ["Alex Rivera"])
    out = redact.line(DEMO_RCA, hashes=hashes, names=names)
    for kept in ("example-org/edge", "edge/nginx.conf", "nginx-edge", "#edge-oncall",
                 "edge request-handling", "worker_connections", "Engage Edge via",
                 "na-east-1", "r2026.12"):
        assert kept in out, (kept, out)
    assert "Alex" not in out and "Rivera" not in out and "Dana" not in out and "Lee " not in out
    assert out.count("[NAME]") >= 3, out


def test_a_name_inside_an_identifier_is_never_replaced():
    hashes = redact.name_hashes(["Edge"])
    for ident in ("example-org/edge", "edge/nginx.conf", "edge-oncall", "edge_pool",
                  "Edge.reload()", "svc=edge", "@edge", "edge:443"):
        assert redact.drop_names(ident, hashes, ["Edge"], word="[NAME]") == ident, ident
    assert redact.drop_names("Ask Edge.", hashes, word="[NAME]") == "Ask [NAME]."
    assert redact.drop_names("Ask edge, then", [], ["Edge"], word="[NAME]") == "Ask [NAME], then"


@pytest.mark.parametrize("text", ["", "   ", "a", "/", "-edge-", "edge"])
def test_drop_names_handles_edges(text):
    assert isinstance(redact.drop_names(text, redact.name_hashes(["edge"]), ["edge"]), str)
