"""Grafana annotations: planned-maintenance windows become context, deploys become change
evidence (egress sample trap N2: maintenance on one LB data-plane host, annotated on every
dashboard as an organisation annotation tagged ``maintenance``)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from boss_engine.vigil import annotations as an
from boss_engine.vigil import grafana_import as gi
from boss_engine.vigil.detect.windows import Finding, hard_from_notes
from boss_engine.vigil.group import group
from boss_engine.vigil.series import SeriesKey
from boss_engine.vigil.settings import VigilSettings
from boss_engine.vigil.sources.grafana_mcp import GrafanaMcpProfile

FIX = Path(__file__).parent / "fixtures"
PAYLOAD = json.loads((FIX / "annotations" / "get_annotations.json").read_text())
W0, W1 = 1797156000, 1797161400                   # 12-13 10:00-11:30 UTC
HOST = "us-west-dp-lb-03"


def F(signal, start, end, region="us-west", host=HOST, severity=60, kind="threshold",
      sev="sev3", notes=(), hard=None):
    labels = (("host", host),) if host else ()
    return Finding(id=f"{signal}{start}{region}{host}", key=SeriesKey(signal, region, labels=labels),
                   kind=kind, direction="up", start=start, end=end, peak_ts=start, observed=20.0,
                   expected=5.0, band_lo=0.0, band_hi=6.0, z=6.0, p_value=1e-6,
                   magnitude_rel=1.0, duration_s=end - start, detectors={"threshold": 6.0},
                   severity=severity, sev=sev, line=5.0 if sev == "sev3" else 20.0,
                   notes=list(notes),
                   hard=hard_from_notes(notes) if hard is None else hard)


def _scope(query='sum by (host) (increase(container_restarts_total{service="lb"}[1h]))'):
    return {"regions": [{"key": "us-west"}, {"key": "us-east"}],
            "signals": [{"id": "restarts", "query": query}, {"id": "rps", "query": "sum(x)"}],
            "signal_sets": [{"id": "vss_a", "dashboard_uid": "egress-lb-dp",
                             "signals": ["restarts", "rps"], "annotations": None}]}


# --- import ------------------------------------------------------------------------------------

def test_the_dashboards_annotation_queries_are_recorded():
    dash = json.loads((FIX / "egress" / "egress-data-plane-b.json").read_text()) \
        if (FIX / "egress" / "egress-data-plane-b.json").exists() else json.loads(
            (FIX / "egress_cp" / "dashboard.json").read_text())
    qs = gi.import_dashboard(dash).annotations
    assert {"kind": "dashboard"}.items() <= qs[0].items()
    assert qs[1]["kind"] == "tags" and qs[1]["tags"] == ["maintenance"] and qs[1]["match_any"]
    other = an.queries_of({"annotations": {"list": [
        {"datasource": {"type": "prometheus", "uid": "vm"}, "name": "Deploys", "expr": "x"},
        {"datasource": {"type": "grafana", "uid": "-- Grafana --"}, "enable": False,
         "target": {"type": "tags", "tags": ["release"]}}]}})
    assert other[0]["kind"] == "other" and other[1]["enabled"] is False


# --- parsing, kinds and scope -------------------------------------------------------------------

def test_the_mcp_answer_is_parsed_and_classified():
    rows = GrafanaMcpProfile.annotations(PAYLOAD)
    s = VigilSettings()
    kinds = {r["id"]: an.classify(r, s.annotations.maintenance_words, s.annotations.deploy_words)
             for r in rows}
    assert kinds == {12: "maintenance", 3: None, 20: "deploy"}          # an alert is neither
    tool, args = GrafanaMcpProfile.annotations_request("egress-lb-dp", ["maintenance"], True,
                                                        W0, W1)
    assert tool == "get_annotations" and args["from"] == W0 * 1000 and args["type"] == "annotation"
    assert args["dashboardUid"] == "egress-lb-dp" and args["matchAny"] is True


def test_scope_from_key_value_and_bare_tags():
    known = {"regions": {"us-west", "us-east"}, "hosts": {HOST, "us-west-dp-lb-01"},
             "services": {"lb"}}
    m = next(r for r in PAYLOAD["Payload"] if r["id"] == 12)
    assert an.scope_of(m, known) == {"regions": ["us-west"], "hosts": [HOST], "services": ["lb"],
                                     "elsewhere": 0}
    kv = {"tags": ["maintenance", "region:us-east", "host:h9"], "text": ""}
    # a key:value naming something this run does not have is never kept verbatim
    assert an.scope_of(kv, known) == {"regions": ["us-east"], "hosts": [], "services": [],
                                      "elsewhere": 1}
    assert an.scope_of({"tags": ["maintenance"], "text": "kernel patch"}, known) == \
        {"regions": [], "hosts": [], "services": [], "elsewhere": 0}


def test_maintenance_words_are_configurable():
    s = VigilSettings.from_dict({"annotations": {"maintenance_words": ["patching"]}})
    a = {"tags": ["patching"], "text": "Patching night", "time": W0 * 1000,
         "timeEnd": W1 * 1000, "id": 1}
    wins, _ = an.windows([a], s, {})
    assert len(wins) == 1
    assert an.windows([dict(a, tags=["maintenance"], text="x")], s, {})[0] == []
    with pytest.raises(Exception):
        VigilSettings.from_dict({"annotations": {"maintenance_words": ["x" * 80]}}).validate()


# --- marking: context only, on the window's scope ---------------------------------------------

def _windows(findings):
    s = VigilSettings()
    rows = GrafanaMcpProfile.annotations(PAYLOAD)
    for r in rows:
        r["dashboards"] = None
    return an.windows(rows, s, an.known_values(findings, _scope()))


def test_findings_inside_the_window_are_context_and_never_a_problem():
    inside = F("restarts", W0 + 300, W1 + 3000)          # increase()[1h] trails the window
    wins, deploys = _windows([inside])
    folded = an.mark([inside], wins, _scope())
    assert inside.explained and "during planned maintenance" in inside.notes[-1]
    assert folded == {"12": [inside.id]} and wins[0]["folded"][0]["signal"] == "restarts"
    assert group([inside]).problems == []
    assert deploys and deploys[0]["kind"] == "deploy" and deploys[0]["service"] == "lb"


def test_real_incidents_near_the_window_are_still_reported():
    before = F("restarts", W0 - 3600, W0 + 900)          # started an hour before the window
    after = F("rps", W1 + 3600, W1 + 7200, host=None)    # after it (no look-back on this query)
    other_host = F("restarts", W0 + 300, W1, host="us-west-dp-lb-01")
    other_region = F("restarts", W0 + 300, W1, region="us-east", host="us-east-dp-lb-03")
    region_wide = F("rps", W0 + 300, W1, host=None)      # host-scoped window: not a host series
    fs = [before, after, other_host, other_region, region_wide]
    wins, _ = _windows(fs)
    assert an.mark(fs, wins, _scope()) == {}
    assert not any(f.explained for f in fs)
    assert len(group(fs).problems) >= 1


def test_an_unscoped_window_covers_its_dashboard_only():
    win = [{"id": "w", "title": "planned", "start": W0, "end": W1, "regions": [], "hosts": [],
            "services": [], "dashboards": ["egress-lb-dp"], "folded": []}]
    mine = F("restarts", W0 + 300, W1, region="us-east", host="h1")
    elsewhere = F("not-on-that-dashboard", W0 + 300, W1, region="us-east", host="h1")
    an.mark([mine, elsewhere], win, _scope())
    assert mine.explained and not elsewhere.explained


def test_query_lookback_extends_only_as_far_as_its_range():
    assert an.lag_s("increase(x[1h])") == 3600 and an.lag_s("rate(x[$__rate_interval])") == 0
    assert an.lag_s("avg_over_time(x[7d])") == an.MAX_LAG_S
    late = F("rps", W0 + 300, W1 + 3600, host=HOST)       # no look-back: runs on an hour
    wins, _ = _windows([late])
    assert an.mark([late], wins, _scope()) == {}


# --- reading: through the source, and when the tool is missing ---------------------------------

class _Reader:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def fetch_annotations(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise self.fail
        return [dict(r) for r in GrafanaMcpProfile.annotations(PAYLOAD)
                if kw.get("tags") is None or set(r.get("tags") or []) & set(kw["tags"])]


def test_fetch_reads_each_query_once_and_marks_organisation_annotations():
    sections = [{"dashboard_uid": "egress-lb-dp", "annotations": [
        {"kind": "dashboard", "enabled": True},
        {"kind": "tags", "tags": ["maintenance"], "match_any": True, "enabled": True}]},
        {"dashboard_uid": "egress-hosts", "annotations": [
            {"kind": "tags", "tags": ["maintenance"], "match_any": True, "enabled": True}]}]
    r = _Reader()
    rows, note = an.fetch(r, sections, W0 - 86400, W1 + 86400)
    assert note is None and len(r.calls) == 2      # the built-in, and the tag query once
    m = next(x for x in rows if x["id"] == 12)
    assert m["dashboards"] is None                                  # organisation-wide


def test_a_missing_tool_is_said_once_and_the_run_carries_on():
    from boss_engine.vigil.sources.base import SourceAuthError

    r = _Reader(fail=SourceAuthError("get_annotations is not granted to the Vigil agents"))
    rows, note = an.fetch(r, [{"dashboard_uid": "d", "annotations": None}], W0, W1,
                          VigilSettings().annotations.maintenance_words)
    assert rows == [] and note.startswith("annotations not read:") and "not granted" in note
    rows, note = an.fetch(object(), [{"dashboard_uid": "d"}], W0, W1)
    assert rows == [] and "cannot read Grafana annotations" in note


def test_the_governed_source_reads_through_the_annotation_tool():
    from boss_engine.vigil.sources.governed_mcp import GovernedSource

    src = GovernedSource.__new__(GovernedSource)
    src.profile = GrafanaMcpProfile({"datasource_uid": "vm"})
    src.name = "grafana-mcp"
    seen = {}

    def read(tool, args):
        seen.update(tool=tool, args=args)
        return PAYLOAD
    src._read = read
    rows = src.fetch_annotations(dashboard_uid=None, tags=["maintenance"], match_any=True,
                                 start=W0, end=W1)
    assert seen["tool"] == "get_annotations" and {r["id"] for r in rows} == {12, 3, 20}


# --- the report ---------------------------------------------------------------------------------

def test_the_report_lists_windows_and_what_they_folded():
    from boss_engine.vigil.report import planned_maintenance

    inside = F("restarts", W0 + 300, W1 + 3000)
    wins, _ = _windows([inside])
    an.mark([inside], wins, _scope())
    rows = planned_maintenance({"windows": wins})
    assert rows[0]["folded"] == 1 and rows[0]["folded_signals"] == ["restarts"]
    assert HOST in rows[0]["scope"] and rows[0]["start"].startswith("2026-12-13T10:00")


# --- review: a broad annotation never hides an incident; restricted regions stay hidden --------

def _org(tags, text, t0=W0, t1=W1, i=50):
    return {"id": i, "tags": tags, "text": text, "time": t0 * 1000, "timeEnd": t1 * 1000,
            "dashboards": None}


def test_an_org_wide_unscoped_maintenance_annotation_folds_nothing():
    f = F("restarts", W0 + 300, W1)
    wins, _ = an.windows([_org(["maintenance"], "Datacentre maintenance")], VigilSettings(),
                         an.known_values([f], _scope()))
    assert len(wins) == 1 and not wins[0]["folds"] and "organisation" in wins[0]["why"]
    assert an.mark([f], wins, _scope()) == {} and not f.explained


def test_a_three_day_window_folds_nothing():
    f = F("restarts", W0 + 300, W1)
    wins, _ = an.windows([_org(["maintenance", "us-west"], "Long freeze", W0, W0 + 3 * 86400)],
                         VigilSettings(), an.known_values([f], _scope()))
    assert not wins[0]["folds"] and "longer than 8 h" in wins[0]["why"]
    assert an.mark([f], wins, _scope()) == {} and not f.explained


def test_a_sev2_or_hard_finding_inside_a_window_stays_a_problem_with_the_note():
    from boss_engine.vigil.report import maintenance_headline, planned_maintenance

    sev2 = F("restarts", W0 + 300, W1, severity=85, sev="sev2")
    hard = F("rps", W0 + 300, W1, severity=80, sev=None, kind="anomaly",
             notes=["hard rule: burn_rate_page"])
    sev3 = F("restarts", W0 + 600, W1, host="us-west-dp-lb-01", severity=50)
    wins, _ = an.windows([_org(["maintenance", "us-west"], "Patch night")], VigilSettings(),
                         an.known_values([sev2, hard, sev3], _scope()))
    folded = an.mark([sev2, hard, sev3], wins, _scope())
    assert folded == {"50": [sev3.id]}
    assert not sev2.explained and not hard.explained and sev3.explained
    assert "during planned maintenance (kept, Sev2)" in sev2.notes[-1]
    assert "(kept, hard rule)" in hard.notes[-1]
    probs = group([sev2, hard, sev3]).problems
    assert probs and sev2.id in probs[0].finding_ids and sev3.id not in probs[0].finding_ids
    rows = planned_maintenance({"windows": wins})
    assert rows[0]["kept"] == 2 and rows[0]["folded"] == 1
    head = maintenance_headline(rows, {"new": [{"during_maintenance": ["Patch night"],
                                                "sev": "sev2"}]})
    assert head == ("1 finding (0 at Sev2) kept as context under maintenance windows; "
                    "1 problem (1 Sev2) occurred during planned maintenance")


def test_a_window_naming_a_restricted_region_never_appears():
    f = F("restarts", W0 + 300, W1)
    known = an.known_values([f], _scope())
    secret = [_org(["maintenance", "region:gov-1"], "Maintenance gov-1 racks", i=60),
              _org(["maintenance", "us-west"], "Maintenance us-west and gov-1", i=61),
              {**_org(["deploy"], "Release to gov-1", i=62)}]
    wins, deploys = an.windows(secret, VigilSettings(), known, private=["gov-1", "Gov One"])
    assert wins == [] and deploys == []
    # an unrestricted run without the private list still never keeps a foreign region tag
    wins, _ = an.windows([secret[0]], VigilSettings(), known)
    assert wins == []


def test_planned_is_not_a_default_maintenance_word():
    assert "planned" not in VigilSettings().annotations.maintenance_words


def test_a_merged_episode_with_a_hard_finding_stays_a_problem_whatever_its_notes():
    from boss_engine.vigil.detect.suite import episodes

    many = [f"note {i}" for i in range(15)]
    first = F("rps", W0 + 300, W0 + 1800, sev=None, kind="anomaly", notes=many)
    hard = F("rps", W0 + 1500, W1, sev=None, kind="anomaly",
             notes=many + ["hard rule: drop_to_zero"])
    (ep,) = episodes([first, hard], VigilSettings())
    assert ep.hard and not any(n.startswith("hard rule:") for n in ep.notes)   # note trimmed
    wins, _ = an.windows([_org(["maintenance", "us-west"], "Patch night")], VigilSettings(),
                         an.known_values([ep], _scope()))
    assert an.mark([ep], wins, _scope()) == {} and not ep.explained
    assert "(kept, hard rule)" in ep.notes[-1] and group([ep]).problems


def test_the_hard_flag_round_trips_and_a_sev3_line_is_not_hard():
    from boss_engine.vigil.detect.windows import hard_from_notes, is_hard

    f = F("rps", W0, W1, sev=None, kind="anomaly", notes=["hard rule: burn_rate_page"])
    d = f.to_dict()
    assert Finding.from_dict(d).hard
    d.pop("hard")                                    # stored before the field existed
    assert Finding.from_dict(d).hard
    assert not is_hard(("threshold_sev3",)) and is_hard(("threshold_sev3", "drop_to_zero"))
    assert not hard_from_notes(["hard rule: threshold_sev3"])
    sev3 = F("restarts", W0 + 300, W1, notes=["hard rule: threshold_sev3"])
    assert not sev3.hard
    wins, _ = an.windows([_org(["maintenance", "us-west"], "Patch night")], VigilSettings(),
                         an.known_values([sev3], _scope()))
    assert an.mark([sev3], wins, _scope()) and sev3.explained       # a Sev3 line folds
