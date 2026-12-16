"""v1.5.3 validation cost (egress evaluation: 163 of 233 findings inconclusive, all chronic burns;
25 validator agents, $9.04, 81% on chronic burns; us-central lost 15 of 20 queries to a budget
admission another transaction held; the agent's own re-query failed every time).

Tokens only where judgement is needed:
- a kind the detector classes as not an incident (chronic burn) is ``context``: never queued;
- reversed re-query + change point elsewhere on a sparse rate is a deterministic reject;
- the run's validation budget ($1 by default) stops admitting agents and labels the rest;
- the agent's queue is ordered by expected value (Sev2 / thresholded first, then severity);
  a series a confirmed threshold breach covers is confirmed without the agent.
And the MCP read path: governed reads reserve budget apart (the busy root cause), a refusal
that clears by itself is retried with backoff, every failed query carries its receipt, an
answer over the point cap is split, and an MCP source can name a direct alternate source.
No database, no network, no model.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from boss_engine.vigil import pipeline as pl
from boss_engine.vigil import validator as val
from boss_engine.vigil import verify as vf
from boss_engine.vigil.detect.windows import Finding
from boss_engine.vigil.series import Series, SeriesKey, SignalMeta
from boss_engine.vigil.settings import VigilSettings
from boss_engine.vigil.store import LocalStore, RunFolder, run_prefix

T0 = 1_765_000_000
KEY = SeriesKey("workflow-failures", "us-east", None, (("workflow", "provision_backend"),))


def _f(fid, *, kind="anomaly", key=KEY, start=T0, severity=44, sev=None, expected=0.004,
       observed=0.02, direction="up"):
    return Finding(id=fid, key=key, kind=kind, direction=direction, start=start, end=start + 3000,
                   peak_ts=start, observed=observed, expected=expected, band_lo=0.0,
                   band_hi=0.01, z=6, p_value=1e-6, magnitude_rel=4.0, duration_s=3000,
                   detectors={"baseline_how": 6}, severity=severity, sev=sev)


def _folder(tmp_path, run="vr_1"):
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    return RunFolder(LocalStore(tmp_path), run_prefix("org", "vt", "p1", run), run_id=run,
                     org_id="org", task_id="vt", period="p1", created_at=now, expires_at=now)


def _disagreeing_ctx():
    """A requery that reverses every finding's deviation (so the checks disagree)."""
    def requery(key, a, b):
        t = np.arange(a, b, 60)
        return Series(key, SignalMeta(kind="errors", unit="ops"), 60, t, np.zeros(len(t)))
    return requery


# ── 1. a chronic burn is context, never queued ──────────────────────────────────────────────────

def test_a_chronic_burn_is_context_and_never_queued_for_an_agent(tmp_path):
    folder = _folder(tmp_path)
    burn, real = _f("burn", kind="chronic_burn"), _f("real", start=T0 + 86400, expected=5.0,
                                                    observed=9.0)
    folder.put("findings.jsonl", pl.jsonl(f.to_dict() for f in (burn, real)))
    asked = []

    def adjudicate(open_, findings, scope):
        asked.extend(v.finding_id for v in open_)
        return []

    got = pl.validate(folder, {"regions": [], "groups": {}}, VigilSettings(),
                      requery=_disagreeing_ctx(), adjudicate=adjudicate)
    assert "burn" not in asked
    rows = {v["finding_id"]: v for v in pl.read_jsonl(folder, "validation.jsonl")}
    assert rows["burn"]["verdict"] == "context"
    assert "not an incident" in rows["burn"]["note"]
    assert got["context"] == 1 and got["settled_without_agent"] >= 1


def test_every_not_an_incident_kind_is_context():
    from boss_engine.vigil.detect.windows import NOT_INCIDENTS

    for kind in NOT_INCIDENTS:
        verdict, note = vf.settle(_f("x", kind=kind), [vf.Check("requery", "disagree", "x")])
        assert verdict == "context" and note


# ── 2. the deterministic reject ────────────────────────────────────────────────────────────────

def _ctx(unit="ops", counter=False):
    s = Series(KEY, SignalMeta(kind="errors", unit=unit, counter=counter), 60,
               np.array([T0]), np.array([0.0]))
    return vf.Context(series={KEY: s})


REVERSED = vf.Check("requery", "disagree", "at 60s the deviation is reversed of what was reported")
ELSEWHERE = vf.Check("changepoint", "disagree", "at 60s the strongest change is 47 min from ...")


def test_reversed_requery_and_a_change_elsewhere_on_a_sparse_rate_is_rejected():
    f = _f("x", expected=0.004)                        # 0.24 events a minute: sparse
    assert vf.is_sparse_rate(f, _ctx())
    assert vf.artefact_on_sparse_rate(f, [REVERSED, ELSEWHERE], _ctx())
    assert vf.artefact_on_sparse_rate(f, [REVERSED, ELSEWHERE], _ctx(unit=None, counter=True))


def test_the_reject_needs_all_three():
    sparse = _f("x", expected=0.004)
    agree_cp = vf.Check("changepoint", "agree", "at the start")
    only_40 = vf.Check("requery", "disagree", "at 60s the deviation is 40% of what was reported")
    assert not vf.artefact_on_sparse_rate(sparse, [REVERSED, agree_cp], _ctx())
    assert not vf.artefact_on_sparse_rate(sparse, [only_40, ELSEWHERE], _ctx())
    dense = _f("y", expected=5.0)                       # 300 events a minute
    assert not vf.artefact_on_sparse_rate(dense, [REVERSED, ELSEWHERE], _ctx())
    assert not vf.artefact_on_sparse_rate(sparse, [REVERSED, ELSEWHERE], _ctx(unit="percent"))


def test_the_reject_is_applied_in_verify_and_never_reaches_the_agent():
    f = _f("sparse", expected=0.004)

    def requery(key, a, b):          # quiet, with one step long before the window
        t = np.arange(a, b, 60)
        v = np.where(t < a + 600, 0.02, 0.0)
        return Series(key, SignalMeta(kind="errors", unit="ops"), 60, t, v)

    s = Series(KEY, SignalMeta(kind="errors", unit="ops"), 300, np.array([T0]), np.array([0.0]))
    vs = vf.verify([f], vf.Context(series={KEY: s}, requery=requery))
    by = {c.check: c for c in vs[0].checks}
    assert by["requery"].result == "disagree" and "reversed" in by["requery"].detail
    assert by["changepoint"].result == "disagree", by["changepoint"].detail
    assert vs[0].verdict == "rejected" and vs[0].note == vf.REJECT_NOTE
    assert not vf.disagreements(vs)          # never put to the agent


# ── 3. the per-run budget and 4. the priority order ────────────────────────────────────────────

class _Jobs:
    """jobs.find / step / spent_on over an in-memory table: admitted runs end when told."""

    def __init__(self, cost=0.36):
        self.rows, self.cost, self.started = {}, cost, []

    def find(self, _c, _p, key):
        return self.rows.get(key)

    def spent_on(self, _c, _p, prefix):
        return {"usd": sum(r["usd"] for k, r in self.rows.items() if k.startswith(prefix))}

    def step(self, _c, _s, _p, *, key, **kw):
        self.caps = getattr(self, "caps", []) + [kw.get("max_usd")]
        row = self.rows.get(key)
        if row is None:
            self.rows[key] = {"ended": False, "usd": 0.0}
            self.started.append(key)
            return {"status": "pending", "answer": None}
        if not row["ended"]:
            return {"status": "pending", "answer": None}
        ans = SimpleNamespace(fields={"verdict": "rejected", "reason": "artefact"}, tokens=10,
                              cost_usd=self.cost, agent_run_id="arun", reason="", engine="scripted",
                              model="", cost=lambda: {"usd": self.cost})
        return {"status": "ended", "answer": ans}

    def end_all(self):
        for r in self.rows.values():
            r["ended"], r["usd"] = True, self.cost


def _adjudicate(monkeypatch, jobs, findings, budget=1.0, signals=()):
    from boss_engine.services import workflow_capability_runner as wcr
    from boss_engine.vigil import jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "find", jobs.find)
    monkeypatch.setattr(jobs_mod, "step", jobs.step)
    monkeypatch.setattr(jobs_mod, "spent_on", jobs.spent_on)
    open_ = [vf.Verdict(f.id, "inconclusive", [REVERSED]) for f in findings]
    scope = {"vigil_run_id": "vr_b", "signals": list(signals),
             "settings": {"validator": {"budget_usd": budget}}}
    try:
        return val.adjudicate(object(), None, "p", None, open_, findings, scope), False
    except wcr.CapabilityWaitError:
        return None, True


def test_the_budget_stops_at_one_dollar_and_labels_the_rest(monkeypatch):
    findings = [_f(f"f{i}", start=T0 + i * 7200, severity=90 - i) for i in range(8)]
    jobs = _Jobs(cost=0.36)
    got, waiting = _adjudicate(monkeypatch, jobs, findings)
    assert waiting and len(jobs.started) == 2          # $0 + 2 x $0.40 estimate fits $1, a 3rd not
    jobs.end_all()
    got, waiting = _adjudicate(monkeypatch, jobs, findings)
    assert not waiting
    checked = [v for v in got if v.adjudicated_by]
    labelled = [v for v in got if v.label == val.NOT_AGENT_CHECKED]
    assert len(checked) == 2 and len(labelled) == 6
    assert jobs.spent_on(None, None, "vr_b:val:")["usd"] <= 1.0
    assert all("validation budget ($1.00)" in v.note for v in labelled)
    assert set(jobs.caps) == {val.ESTIMATE_USD}       # each run capped at the estimate


def test_a_zero_budget_checks_nothing(monkeypatch):
    jobs = _Jobs()
    got, waiting = _adjudicate(monkeypatch, jobs, [_f("a"), _f("b", start=T0 + 9000)], budget=0)
    assert not waiting and not jobs.started
    assert all(v.label == val.NOT_AGENT_CHECKED for v in got)


def test_the_queue_is_ordered_by_expected_value_not_file_order(monkeypatch):
    other = SeriesKey("api-5xx-ratio", "us-east")
    low_on_line = _f("line", key=other, severity=30)     # thresholded signal, low severity
    sev2 = _f("sev2", severity=20, sev="sev2")
    high = _f("high", severity=95)
    plain = _f("plain", severity=40)
    signals = [{"id": "api-5xx-ratio", "title": "API 5xx ratio", "query": "x", "kind": "errors",
                "threshold": {"sev2": 5.0, "sev3": 1.0, "direction": "up"}}]
    order = sorted([plain, high, low_on_line, sev2],
                   key=lambda f: val.priority(f, val.threshold_signals({"signals": signals})))
    # On a line first (the thresholded signal, then the Sev2 finding, by severity), then the rest.
    assert [f.id for f in order] == ["line", "sev2", "high", "plain"]
    jobs = _Jobs()
    _adjudicate(monkeypatch, jobs, [plain, high, low_on_line, sev2], budget=0.8,
                signals=signals)
    assert [k.split(":")[-1] for k in jobs.started] == ["line", "sev2"]


def test_a_series_a_threshold_already_confirmed_never_goes_to_the_agent():
    line = _f("line", kind="threshold", sev="sev2")
    same = _f("same", start=T0 + 600)
    elsewhere = _f("elsewhere", start=T0 + 5 * 86400)
    dip = _f("dip", start=T0 + 600, direction="down")       # a dip during an upward breach
    verdicts = [vf.Verdict("line", "confirmed"), vf.Verdict("same", "inconclusive"),
                vf.Verdict("elsewhere", "inconclusive"), vf.Verdict("dip", "inconclusive")]
    got = val.confirmed_by_threshold(verdicts[1:], [line, same, elsewhere, dip], verdicts)
    assert [(v.finding_id, v.verdict) for v in got] == [("same", "confirmed")]
    assert "line on this series is breached" in got[0].note


def test_the_budget_is_a_setting_with_plain_words_help():
    from boss_engine.vigil import settings_docs
    from boss_engine.vigil.settings import SettingsError

    assert VigilSettings().validator.budget_usd == 1.0
    assert VigilSettings.from_dict({"validator": {"budget_usd": 2.5}}).validator.budget_usd == 2.5
    doc = settings_docs.registry()["knobs"]["validator.budget_usd"]
    assert "not agent-checked" in doc["doc"] and doc["unit"] == "USD"
    with pytest.raises(SettingsError):
        VigilSettings.from_dict({"validator": {"budget_usd": -1}}).validate()


# ── 5. the MCP read path ───────────────────────────────────────────────────────────────────────

def test_a_governed_read_reserves_budget_apart(monkeypatch):
    """The busy root cause: a transient read's reservation is taken in its own transaction."""
    from boss_engine.services import agent_loop
    from boss_engine.services.skill_runtime import SkillRuntimeService

    seen = {}

    def invoke(self, *a, **kw):
        seen.update(kw)
        return {"status": "succeeded", "result": {}}

    monkeypatch.setattr(SkillRuntimeService, "invoke", invoke)
    server = {"id": "mcp_1", "name": "grafana", "tools": [{"name": "query_prometheus"}]}
    monkeypatch.setattr(agent_loop, "_mcp_skill_spec", lambda s, t: {"id": "mcp.x", "policy": {}},
                        raising=False)
    try:
        agent_loop._invoke_mcp_skill(None, SimpleNamespace(), "p", server,
                                     {"name": "query_prometheus"}, {}, run_id="r", step=0,
                                     actor="usr_a", transient_read=True)
    except Exception:  # noqa: BLE001 — only the keyword matters here
        pass
    assert seen.get("reserve_apart") is True


def test_a_refusal_that_clears_by_itself_is_busy_and_names_its_receipt():
    from boss_engine.vigil.sources.base import SourceBadQuery, SourceBusy
    from boss_engine.vigil.sources.governed_mcp import failed_read

    busy = failed_read("query_prometheus", {
        "id": "inv_123", "status": "denied",
        "reason": "budget refused: Budget admission is busy with another transaction. Retry shortly.",
        "budget": {"transient": True}})
    assert isinstance(busy, SourceBusy) and busy.reason == "busy"
    assert "inv_123" in busy.message and busy.receipt == "inv_123"
    bad = failed_read("query_prometheus", {"id": "inv_9", "status": "failed",
                                           "result": {"error": "parse error at char 3"}})
    assert isinstance(bad, SourceBadQuery) and "parse error" in bad.message


class _FlakySource:
    def __init__(self, errors):
        self.errors = list(errors)

    def capabilities(self):
        return SimpleNamespace(promql_pushdown=False, promql=False)

    def query_range(self, sq, start, end, step, dims=None):
        if self.errors:
            raise self.errors.pop(0)
        t = np.arange(start, end, step)
        return [Series(SeriesKey(sq.id, dims and next(iter(dims.values()))), sq.meta, step, t,
                       np.ones(len(t)))]


def _scope():
    return {"period": {"start": T0, "end": T0 + 7200}, "baseline_weeks": 0, "step_s": 300,
            "signals": [{"id": "rps", "title": "RPS", "query": "sum(rate(x[5m]))",
                         "kind": "traffic", "datasource": {}}]}


def test_a_busy_query_is_retried_with_backoff_and_a_bad_one_has_a_receipt():
    from boss_engine.vigil.sources.base import SourceBadQuery, SourceBusy

    def busy():
        e = SourceBusy("query_prometheus was refused for now: busy (invocation inv_1)")
        e.receipt = "inv_1"
        return e

    slept = []
    got = pl.collect_region({"key": "us-central"}, _scope(),
                            _FlakySource([busy(), busy(), busy(), busy()]), sleep=slept.append)
    assert got["coverage"]["status"] == "collected" and not got["coverage"]["signals_failed"]
    assert slept == [1.0, 2.0, 4.0, 8.0]                # past the 3 ordinary attempts
    bad = SourceBadQuery("query_prometheus failed: parse error (invocation inv_7)")
    bad.receipt = "inv_7"
    got = pl.collect_region({"key": "us-central"}, _scope(), _FlakySource([bad]),
                            sleep=slept.append)
    (row,) = got["coverage"]["signals_failed"]
    assert row["signal"] == "rps" and row["region"] == "us-central"
    assert row["receipt"] == "inv_7" and "parse error" in row["detail"]


def test_the_report_lists_every_failed_query_with_its_receipt_and_the_context():
    from boss_engine.vigil import report as rp
    from boss_engine.vigil.render import html, markdown

    cov = [{"region": "us-central", "status": "collected", "series": 8, "gap_buckets": 0,
            "signals_failed": [{"signal": "api-5xx", "region": "us-central", "reason": "busy",
                                "detail": "refused for now", "receipt": "inv_1"}]}]
    burn = {"id": "burn", "kind": "chronic_burn", "direction": "up", "start": 0, "end": 300,
            "key": {"signal": "workflow-failures", "region": "us-east"}, "severity": 44}
    left = {"id": "left", "kind": "anomaly", "direction": "up", "start": 600, "end": 900,
            "key": {"signal": "workflow-failures", "region": "us-east"}, "severity": 44}
    doc = rp.build(task={"id": "t", "name": "Weekly"}, period=(0, 7 * 86400), version=1,
                   generated_at=0, expires_at="2027-01-01T00:00:00Z", scope={"regions": []},
                   coverage=cov, health={"fleet": {"grade": "Watch", "score": 80}}, heatmap={},
                   availability_history={}, problems=[], resolved=[], findings=[burn, left],
                   verdicts={"burn": {"verdict": "context", "note": "context"},
                             "left": {"verdict": "inconclusive", "label": "not agent-checked"}},
                   sparklines={})
    assert [r["id"] for r in doc["appendix"]["context"]] == ["burn"]
    assert doc["appendix"]["inconclusive"][0]["label"] == "not agent-checked"
    counts = rp.counts(doc)
    assert counts["context_findings"] == 1 and counts["not_agent_checked"] == 1
    assert doc["appendix"]["coverage"][0]["signals_failed"] == [
        {"signal": "api-5xx", "region": "us-central", "reason": "busy", "receipt": "inv_1"}]
    for out in (html.render(doc), markdown.render(doc)):
        assert "Queries that failed (1)" in out and "inv_1" in out and "api-5xx" in out
        assert "refused for now" not in out          # the error's words stay in the run log
        assert "not agent-checked" in out and "Context, not incidents" in out


def _governed(cap):
    from dataclasses import replace

    from boss_engine.vigil.sources.governed_mcp import GovernedSource

    src = GovernedSource(None, None, "p", {"id": "mcp_1", "name": "grafana"},
                         {"query_tool": "query_prometheus", "dashboard_tool": "get_dashboard_by_uid",
                          "profile": "grafana_mcp", "profile_options": {"datasource_uid": "vm"}})
    src._caps = replace(src._caps, max_points_per_query=cap)
    return src


def test_an_answer_over_the_point_cap_is_split_not_refused():
    from boss_engine.vigil.sources.base import SignalQuery

    src = _governed(cap=150)
    reads = []

    def read(tool, args):
        reads.append((args["startTime"], args["endTime"]))
        lo = datetime.strptime(args["startTime"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        hi = datetime.strptime(args["endTime"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        ts = range(int(lo.timestamp()), int(hi.timestamp()) + 1, 60)
        return {"data": [{"metric": {"operation": op}, "values": [[t, "1"] for t in ts]}
                         for op in ("a", "b")]}

    src._read = read
    sq = SignalQuery(id="rps", query="sum by (operation) (rate(x[5m]))",
                     meta=SignalMeta(kind="traffic"))
    got = src.query_range(sq, T0 - T0 % 60, T0 - T0 % 60 + 3 * 3600, 60, {"region": "us-east"})
    assert len(reads) > 1                                   # 2 x 181 points > 150: split
    assert {s.key.labels for s in got} == {(("operation", "a"),), (("operation", "b"),)}
    assert all(np.isfinite(s.v).sum() >= 170 for s in got)


def test_the_agent_requery_goes_through_the_governed_source_and_its_profile(monkeypatch):
    from boss_engine.vigil import sources_config as sc
    from boss_engine.vigil import tasks

    src = _governed(cap=100_000)
    calls = []

    def read(tool, args):
        calls.append((tool, args.get("datasourceUid"), args.get("stepSeconds")))
        return {"data": [{"metric": {"workflow": "provision_backend", "region": "us-east"},
                          "values": [[T0 - T0 % 60 + 60 * i, "0.01"] for i in range(30)]}]}

    src._read = read
    monkeypatch.setattr(sc, "build", lambda *a, **k: src)
    scope = {"org_id": "org", "source_id": "vs_1", "project_id": "operations",
             "workflow_run_id": "wfr_1", "signals": [{"id": "workflow-failures",
                                                      "title": "Workflow failures/s by workflow",
                                                      "query": "sum by (workflow) (rate(f[5m]))",
                                                      "kind": "errors", "datasource": {}}]}
    fn = tasks.requery_for_scope(None, None, scope)
    got = fn(KEY, T0 - T0 % 60, T0 - T0 % 60 + 1800)
    assert calls and calls[0] == ("query_prometheus", "vm", 60)
    assert got is not None and got.key.labels == KEY.labels


# ── 6. the alternate source ────────────────────────────────────────────────────────────────────

class _Rows:
    def __init__(self, row, *more):
        self.rows = [row, *more]

    def execute(self, *_a, **_k):
        row = self.rows.pop(0) if len(self.rows) > 1 else self.rows[0]
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: row),
                               scalar=lambda: row)


def test_an_mcp_source_names_a_direct_prometheus_as_its_alternate():
    from boss_engine.vigil import sources_config as sc

    assert sc.check_alternate(_Rows({"kind": "victoriametrics", "archived_at": None}), "org",
                              "vs_vm") == "vs_vm"
    for row, words in (({"kind": "mcp", "archived_at": None}, "direct Prometheus"),
                       ({"kind": "prometheus", "archived_at": "2026-12-01"}, "archived"),
                       (None, "of this organization")):
        with pytest.raises(sc.SourceConfigError, match=words):
            sc.check_alternate(_Rows(row), "org", "vs_x")
    assert "alternate_source_id" in sc._CONFIG_KEYS["mcp"]


def test_validation_reads_the_alternate_source_when_one_is_set(monkeypatch):
    from boss_engine.vigil import sources_config as sc
    from boss_engine.vigil import tasks

    asked = []

    class Direct:
        def capabilities(self):
            return SimpleNamespace(promql=True)

        def query_range(self, sq, start, end, step, dims=None):
            asked.append((sq.query, dims))
            t = np.arange(start, end, step)
            return [Series(KEY, sq.meta, step, t, np.full(len(t), 0.02))]

    monkeypatch.setattr(sc, "build", lambda *a, **k: Direct())
    scope = {"org_id": "org", "source_id": "vs_mcp", "project_id": "operations",
             "signals": [{"id": "workflow-failures", "title": "Workflow failures/s",
                          "query": "sum by (workflow) (rate(f[5m]))", "kind": "errors",
                          "datasource": {}}]}
    live = {"kind": "victoriametrics", "archived_at": None}
    cov = tasks.coverage_for_scope(_Rows({"alternate_source_id": "vs_vm"}, live), None, scope)
    assert cov["alternate"] is not None
    got = cov["alternate"](KEY, T0, T0 + 1800)
    assert got is not None and asked and "rate(f[5m])" in asked[0][0]
    none = tasks.coverage_for_scope(_Rows({}), None, scope)
    assert none["alternate"] is None
    # Archived since it was picked: refused at use.
    gone = {"kind": "victoriametrics", "archived_at": "2026-12-15T00:00:00Z"}
    archived = tasks.coverage_for_scope(_Rows({"alternate_source_id": "vs_vm"}, gone), None, scope)
    assert archived["alternate"] is None


def test_a_capped_run_carries_its_cap_to_the_kernel(monkeypatch):
    import inspect

    from boss_engine.services import agent_loop, agent_steps

    seen = {}
    monkeypatch.setattr(agent_steps, "held_skills", lambda *_a, **_k: [])
    monkeypatch.setattr(agent_steps, "choose_playbooks", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(agent_steps, "linked_playbook", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_steps, "offered_servers", lambda *_a, **_k: [{"id": "s", "name": "t"}])
    monkeypatch.setattr(agent_steps, "agent_brief", lambda *_a, **_k: "")
    monkeypatch.setattr(agent_steps, "products_of", lambda *_a, **_k: {})
    monkeypatch.setattr(agent_steps, "_used_skills", lambda *_a, **_k: [])
    monkeypatch.setattr(agent_loop, "run_agent_loop",
                        lambda *_a, **kw: seen.update(kw["finalize_ctx"]["agent_step"])
                        or {"run_id": "arun", "status": "completed", "output_text": "{}"})
    agent_steps.run(None, SimpleNamespace(), "p", instructions="read", role_key="vigil_validator",
                    max_usd=val.ESTIMATE_USD)
    assert seen.get("max_usd") == val.ESTIMATE_USD
    src = inspect.getsource(agent_loop._drive_run_on_kernel)
    assert "max_usd_micros" in src and "cost_lookahead=True" in src


def test_a_capped_stop_answers_before_the_cap_is_crossed():
    from boss_engine.kernel.policies import Caps

    caps = Caps(max_steps=8, answer="extra", max_usd_micros=400_000, cost_lookahead=True)
    over = SimpleNamespace(usage=SimpleNamespace(cost_usd_micros=410_000), step=2, reasks=0,
                           extra={}, out_of_time=False, last_cost=150_000)
    near = SimpleNamespace(usage=SimpleNamespace(cost_usd_micros=300_000), step=2, reasks=0,
                           extra={}, out_of_time=False, last_cost=150_000)
    assert caps.decide(over).kind == "answer"
    assert caps.decide(near).kind == "answer"           # one more turn would cross it


def test_a_spike_over_a_sev_line_still_surfaces_through_its_threshold_finding():
    """Spikes are context (never a problem, never agent-checked); the Sev line it crossed is a
    threshold finding of its own, which is not context and is listed as a breach."""
    from boss_engine.vigil import report as rp

    spike = {"id": "spike", "kind": "spike", "direction": "up", "start": 0, "end": 300,
             "key": {"signal": "api-5xx-ratio", "region": "us-east"}, "severity": 60}
    line = {"id": "line", "kind": "threshold", "direction": "up", "sev": 2, "line": 5.0,
            "start": 0, "end": 300, "duration_s": 300, "peak": 8.0,
            "key": {"signal": "api-5xx-ratio", "region": "us-east"}, "severity": 90,
            "detectors": {"threshold": 1.0}}
    assert vf.settle(_f("s", kind="spike"), [])[0] == "context"
    assert vf.settle(_f("t", kind="threshold"), [vf.Check("coverage", "agree", "ok")])[0] == \
        "confirmed"
    doc = rp.build(task={"id": "t", "name": "Weekly"}, period=(0, 7 * 86400), version=1,
                   generated_at=0, expires_at="2027-01-01T00:00:00Z", scope={"regions": []},
                   coverage=[], health={"fleet": {"grade": "Watch", "score": 80}}, heatmap={},
                   availability_history={}, problems=[], resolved=[], findings=[spike, line],
                   verdicts={"spike": {"verdict": "context"}, "line": {"verdict": "confirmed"}},
                   sparklines={})
    assert [b["id"] for b in doc["threshold_breaches"]["breaches"]] == ["line"]
    assert [r["id"] for r in doc["appendix"]["context"]] == ["spike"]
