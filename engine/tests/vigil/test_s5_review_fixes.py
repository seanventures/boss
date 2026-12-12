"""Operation Vigil S5, the #543 review items (no database, no model):

- a YAML alias/anchor bomb, a deep nest or an oversize document is refused at once;
- literal secrets of every shape the review named are refused;
- an engine pin arrives only from code (a finalize_ctx dict's pin is dropped);
- under pytest no Vigil agent reaches any engine but the scripted one, CLI or SDK, whatever
  keys the environment holds, at the agent and at the adapter boundary;
- learnings carry no metric names and no requester/customer/owner names;
- log lines lose IPv6 addresses, session/request ids, long ids and requester names;
- the validator and root-cause agents are offered no skill that proposes or writes;
- the validator agent is asked ONLY about findings whose deterministic checks disagree.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from boss_engine.vigil import agents, engines, feedback, redact
from boss_engine.vigil import pipeline as pl
from boss_engine.vigil import skills as hs
from boss_engine.vigil.detect.windows import Finding
from boss_engine.vigil.series import SeriesKey
from boss_engine.vigil.settings import VigilSettings
from boss_engine.vigil.store import LocalStore, RunFolder, run_prefix

# ── the YAML bomb ─────────────────────────────────────────────────────────────────────────────

BOMB = ("kind: health_model\nname: x\n"
        "a: &a [x,x,x,x,x,x,x,x,x]\nb: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a]\n"
        "c: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b]\nd: &d [*c,*c,*c,*c,*c,*c,*c,*c,*c]\n"
        "e: &e [*d,*d,*d,*d,*d,*d,*d,*d,*d]\nf: &f [*e,*e,*e,*e,*e,*e,*e,*e,*e]\n"
        "g: [*f,*f,*f,*f,*f,*f,*f,*f,*f]\n")


def test_an_alias_bomb_is_refused_before_it_expands():
    t0 = time.monotonic()
    with pytest.raises(hs.SkillError, match="anchor"):
        hs.parse(BOMB)
    with pytest.raises(hs.SkillError, match="alias|anchor"):
        hs.parse("```yaml\nkind: health_model\nname: x\nb: *nothing\n```")
    assert time.monotonic() - t0 < 0.5


def test_depth_node_and_size_caps():
    with pytest.raises(hs.SkillError, match="nests deeper"):
        hs.parse("kind: health_model\nname: x\nv: " + "[" * 40 + "]" * 40)
    with pytest.raises(hs.SkillError, match="nodes"):
        hs.parse("kind: health_model\nname: x\nv: [" + ",".join(["1"] * 25_000) + "]")
    with pytest.raises(hs.SkillError, match="larger than"):
        hs.parse("kind: health_model\nname: x\nd: '" + "a" * 300_000 + "'")
    assert hs.parse(hs.demo_skill_text())["name"] == "demo-fleet"


# ── literal secrets ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("extra", [
    {"investigate": {"logs": [{"source": "ts_1", "aws_secret_access_key": "x" * 20}]}},
    {"investigate": {"logs": [{"source": "ts_1", "passphrase": "correct horse"}]}},
    {"investigate": {"logs": [{"source": "ts_1", "pwd": "hunter22"}]}},
    {"investigate": {"hosts": [{"name": "db", "host_id": "h1",
                                "notes": "log in as root, password: Tr0ub4dor&3"}]}},
    {"description": "alerts: https://hooks.slack.com/services/T0000/B0000/XXXXXXXXXXXXXXXXXXXX"},
    {"investigate": {"hosts": [{"name": "db", "kubectl_context": "prod",
                                "secret_ref": "hunter2-literal"}]}},
    {"description": "the key is 9fT3kQx7LmZp2Wv8RyB4nHc6JdE1sUa0"},
    {"description": "dsn postgres://app:s3cret@db.internal:5432/app"},
])
def test_every_secret_shape_is_refused(extra):
    doc = hs.normalise({"name": "x", **extra})
    assert hs.secret_problems(doc), extra


def test_references_and_ordinary_text_pass():
    doc = hs.normalise({"name": "x", "description": "Checkout and auth-api objectives.",
                        "investigate": {"hosts": [{"name": "prod", "kubectl_context": "prod",
                                                   "secret_ref": "sr_abc123"}],
                                        "tickets": {"services": {"auth-api": {
                                            "components": ["Login"]}}}},
                        "slis": {"errors": {"signal": "e", "query":
                                            'sum(rate(http_requests_total{code="5xx"}[5m]))'}}})
    assert hs.secret_problems(doc) == []
    assert hs.secret_problems(hs.normalise(hs.parse(hs.demo_skill_text()))) == []


# ── the engine pin comes from code only ───────────────────────────────────────────────────────

def test_a_pin_in_a_finalize_ctx_dict_is_dropped_and_only_the_keyword_stamps_one():
    from boss_engine.services.agent_loop import _with_engine_pin

    forged = {"agent_step": {"role_key": "x", "engine_pin": {"engine": "codex", "model": "m"}},
              "engine_pin": {"engine": "codex"}}
    out = _with_engine_pin(forged, None)
    assert "engine_pin" not in out["agent_step"] and "engine_pin" not in out
    assert forged["agent_step"]["engine_pin"]          # the caller's dict is not mutated
    pinned = _with_engine_pin(forged, {"engine": "Scripted", "model": "scripted-v1"})
    assert pinned["agent_step"]["engine_pin"] == {"engine": "scripted", "model": "scripted-v1"}
    assert pinned["agent_step"]["role_key"] == "x"


def test_the_kernel_checkpoint_store_carries_no_pin():
    from boss_engine.kernel.checkpoint import AgentRunsStore

    cp = AgentRunsStore(None, finalize_ctx={"agent_step": {"engine_pin": {"engine": "codex"},
                                                         "role_key": "r"}})
    assert cp.finalize_ctx == {"agent_step": {"role_key": "r"}}


# ── no real model in tests ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("engine_name", ["claude_code", "codex", "gemini_cli", "openai", "azure",
                                         "claude_agent_sdk", "ollama", "bedrock"])
def test_any_real_engine_is_refused_in_tests_whatever_keys_are_set(engine_name, monkeypatch):
    engine = engine_name
    monkeypatch.delenv(engines.REAL_ENGINE_OPT_IN, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-real-key")
    with pytest.raises(engines.RealEngineInTests):
        agents.run_agent(None, None, "p", role="validator", engine=engine, model="",
                         ask="VALIDATOR.")
    token = engines.IN_VIGIL_AGENT.set("root_cause")
    try:
        with pytest.raises(engines.RealEngineInTests):
            from boss_engine.services import model_routing

            model_routing.adapter_for(model_routing.ModelChoice(engine, "t"), None, object(),
                                      None)
    finally:
        engines.IN_VIGIL_AGENT.reset(token)
    engines.refuse_real_in_tests("scripted")                     # the conformance engine is fine


# ── learnings and logs ────────────────────────────────────────────────────────────────────────

def test_learning_text_strips_metric_names_and_seen_names():
    hashes = tuple(redact.name_hashes(["Ann Requester", "Northwind Traders"]))
    text = ("http_requests_total{code='5xx'} on checkout-api rose to 8% after Northwind's "
            "config push; Ann paged; container_memory_working_set_bytes high; "
            "data-plane-5xx-ratio doubled")
    got = feedback.learning_text(text, name_hashes=hashes,
                                 metric_names=("data-plane-5xx-ratio",))
    low = got.lower()
    for gone in ("http_requests_total", "container_memory", "data-plane-5xx-ratio",
                 "northwind", "ann", "8"):
        assert gone not in low, (gone, got)
    assert "config push" in got and "checkout-api" in got


def test_log_lines_lose_ipv6_session_ids_long_ids_and_requester_names():
    hashes = redact.name_hashes(["Ann Lee"])
    raw = ("at 10:20:30 from 2001:db8::8a2e:370:7334 and fe80::1%eth0 session=ab12cd sid=9 "
           "req_id=7f3a9c8e1b2d4f6a8c0e user Ann Lee ok 3fa85f6457174562b3fc2c963f66afa6 "
           "token dGhpc2lzYXZlcnlsb25nYmFzZTY0aWQxMjM0NQ==")
    got = redact.line(raw, hashes=hashes)
    for gone in ("2001:db8", "fe80", "ab12cd", "7f3a9c8e", "Ann", "Lee", "3fa85f64",
                 "dGhpc2lz"):
        assert gone not in got, (gone, got)
    assert "10:20:30" in got                                    # a time is not an address


def test_stored_ticket_titles_lose_the_requester_name():
    from boss_engine.vigil import impact as im

    t = im.Ticket("SUP-1", "Ann Lee: checkout fails", 0, requester="Ann Lee",
                  customer="Northwind")
    assert "Ann" not in t.stored(redact.name_hashes(t.names()))["title"]


# ── read-only agents ──────────────────────────────────────────────────────────────────────────

def test_the_validator_and_root_cause_are_offered_no_writing_skill():
    assert {"boss.propose_fix", "knowledge.propose"} <= agents.WRITE_SKILLS
    assert agents.READ_ONLY_ROLES == {"validator", "root_cause"}


# ── validator gating ──────────────────────────────────────────────────────────────────────────

def _f(fid, start):
    return Finding(id=fid, key=SeriesKey("rps", "eu-west-1", "checkout"), kind="anomaly",
                   direction="down", start=start, end=start + 3600, peak_ts=start, observed=1.0,
                   expected=2.0, band_lo=1.8, band_hi=2.2, z=-6, p_value=1e-5,
                   magnitude_rel=-0.5, duration_s=3600, detectors={"baseline_how": -6},
                   severity=60)


def test_the_validator_agent_is_asked_only_about_disagreements(tmp_path):
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    folder = RunFolder(LocalStore(tmp_path), run_prefix("org", "vt", "p1", "vr_1"), run_id="vr_1",
                       org_id="org", task_id="vt", period="p1", created_at=now, expires_at=now)
    t0 = 1_765_000_000
    agreed, maint, excluded = _f("agreed", t0), _f("maint", t0 + 86400), _f("excl", t0 + 2 * 86400)
    folder.put("findings.jsonl", pl.jsonl(f.to_dict() for f in (agreed, maint, excluded)))
    settings = VigilSettings.from_dict({"series_overrides": [{
        "match": {"signal": "rps"},
        "exclude": [{"start": excluded.start - 60, "end": excluded.end + 60,
                     "reason": "data_issue"}]}]})
    changes = [{"kind": "maintenance", "at": maint.start - 60, "end": maint.end + 60,
                "title": "patching"}]
    asked = []

    def adjudicate(open_, findings, scope):
        asked.extend(v.finding_id for v in open_)
        return []

    got = pl.validate(folder, {"regions": [], "groups": {}}, settings, changes=changes,
                      adjudicate=adjudicate)
    assert asked == ["maint"]                       # agreed: confirmed; excluded: rejected
    assert (got["confirmed"], got["inconclusive"], got["rejected"]) == (1, 1, 1)
    asked.clear()
    off = VigilSettings.from_dict({**settings.to_dict(), "validator": {"adjudicate": False}})
    pl.validate(folder, {"regions": [], "groups": {}}, off, changes=changes,
                adjudicate=adjudicate)
    assert asked == []


def test_a_dry_run_never_asks_an_agent_and_says_why(tmp_path):
    """Acceptance (re-walk after #557): previews with 9-19 findings queued validator agents one
    at a time (5-10 min a toggle, a real run waiting behind). A dry run validates with the
    deterministic checks only, makes no agent call and spends nothing."""
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    folder = RunFolder(LocalStore(tmp_path), run_prefix("org", "vt", "p1", "vr_2"), run_id="vr_2",
                       org_id="org", task_id="vt", period="p1", created_at=now, expires_at=now)
    t0 = 1_765_000_000
    maint = _f("maint", t0 + 86400)
    folder.put("findings.jsonl", pl.jsonl(f.to_dict() for f in (maint,)))
    changes = [{"kind": "maintenance", "at": maint.start - 60, "end": maint.end + 60,
                "title": "patching"}]

    def adjudicate(open_, findings, scope):
        raise AssertionError("a dry run asked the validator agent")

    got = pl.validate(folder, {"regions": [], "groups": {}, "dry_run": True}, VigilSettings(),
                      changes=changes, adjudicate=adjudicate)
    assert got["adjudicated"] == 0 and got["validator_tokens"] == 0 and got["validator_usd"] == 0
    notes = [v["note"] for v in pl.read_jsonl(folder, "validation.jsonl")]
    assert notes == [pl.PREVIEW_NOTE] == ["agent check skipped in preview"]


def test_the_validate_step_wires_no_agent_for_a_dry_run(monkeypatch):
    from boss_engine.vigil import capabilities as caps

    calls = []
    monkeypatch.setattr(caps, "ADJUDICATOR", lambda *a, **k: calls.append(a) or [])
    seen = {}

    def fake_validate(folder, scope, settings, **kw):
        seen["adjudicate"] = kw.get("adjudicate")
        return {"validated": 0}

    monkeypatch.setattr(pl, "validate", fake_validate)
    monkeypatch.setattr(caps, "_folder", lambda *a: object())
    monkeypatch.setattr(caps, "_scope", lambda f: {"dry_run": True, "regions": []})
    monkeypatch.setattr(caps, "_settings_of", lambda scope: VigilSettings())
    from boss_engine.vigil import changes as ch, runs, tasks

    monkeypatch.setattr(tasks, "requery_for_scope", lambda *a: None)
    monkeypatch.setattr(tasks, "coverage_for_scope",
                        lambda *a: {"alternate": None, "up": None, "resets": None})
    monkeypatch.setattr(ch, "collect", lambda *a: [])
    monkeypatch.setattr(runs, "add_counts", lambda *a: None)
    monkeypatch.setattr(runs, "refresh_spend", lambda *a: None)
    caps._validate_step(None, None, "p", {}, {"vigil_run_id": "vr_x"})
    assert seen["adjudicate"] is None and calls == []


def test_root_cause_card_prose_is_redacted_and_no_name_hash_is_kept():
    from boss_engine.vigil import impact as im
    from boss_engine.vigil import rootcause

    hashes = redact.name_hashes(["Ann Lee"])
    ans = agents.Answer(fields={"cause": "Ann Lee pushed config from 2001:db8::1 session=abc123",
                                "first_failure": "5xx at 10.0.0.12", "impact": "Ann's shoppers",
                                "evidence": [{"kind": "ticket", "ref": "SUP-1",
                                              "title": "Ann Lee reports"}]},
                        outcome="completed", reason="", engine="scripted", model="", agent_run_id="")
    card = rootcause.card_from(ans, {"id": "p"}, {"problem": {}}, hashes)
    blob = str(card)
    for gone in ("Ann", "Lee", "2001:db8", "abc123", "10.0.0.12"):
        assert gone not in blob, (gone, blob)
    t = im.Ticket("SUP-1", "x", 10, requester="Ann Lee")
    got = im.match_problems([{"id": "p", "start": 0, "end": 100, "services": ["x"],
                              "regions": []}], (0, 100),
                            {"scope": {}, "sources": [lambda *a: [t]]})
    assert "name_hashes" not in got
