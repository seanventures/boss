"""Import classification on a realistic sample: six Grafana dashboards for an egress proxy
(API gateway and load balancer, control and data planes, hosts, fleet) and its 46 alert rules,
read through the ``grafana_mcp`` source's ``alerting_rules_read``."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from boss_engine.vigil import grafana_import as gi

FIX = Path(__file__).parent / "fixtures" / "egress"
DASHBOARDS = ("egress-control-plane-a", "egress-data-plane-a", "egress-control-plane-b", "egress-data-plane-b",
              "egress-hosts", "egress-fleet")


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())


def signals(name, **kw):
    return gi.import_dashboard(load(name), **kw).signals


def by_title(name, **kw):
    out = {}
    for s in signals(name, **kw):
        out.setdefault(s.panel_title, s)
    return out


def _find(sigs, prefix):
    hits = [s for t, s in sigs.items() if t.startswith(prefix)]
    assert hits, prefix
    return hits[0]


# panel title prefix -> (kind, direction)
EXPECT = {
    "egress-data-plane-a": {
        "Upstream retries/s": ("errors", "up_bad"),
        "Outlier ejections/min": ("errors", "up_bad"),
        "Qdisc TBF drops/s": ("saturation", "up_bad"),
        "Qdisc TBF overlimits/s": ("saturation", "up_bad"),
        "4xx ratio by region": ("errors", "up_bad"),
        "Active downstream connections": ("traffic", "down_bad"),
        "Unhealthy upstream hosts": ("saturation", "up_bad"),
        "5xx ratio by region": ("errors", "up_bad"),
        "Requests/s by region": ("traffic", "down_bad"),
        "Healthy upstream hosts %": ("availability", "down_bad"),
    },
    "egress-control-plane-a": {
        "API 4xx/s by operation": ("errors", "up_bad"),
        "API 5xx/s by operation": ("errors", "up_bad"),
        "Managed resources": ("other", "both"),
        "API requests/s by operation": ("traffic", "down_bad"),
    },
    "egress-hosts": {
        "Conntrack drops/s": ("saturation", "up_bad"),
        "Qdisc + NIC drops/s": ("saturation", "up_bad"),
        "Running containers per host": ("saturation", "down_bad"),
        "Top 10 containers by connections": ("saturation", "up_bad"),
        "Top 10 containers by packet drops/s": ("saturation", "up_bad"),
        "OOM kills per hour": ("errors", "up_bad"),
        "Container restarts per hour": ("errors", "up_bad"),
        "CPU busy %": ("saturation", "up_bad"),
    },
    "egress-fleet": {
        "Max qdisc drops/s": ("saturation", "up_bad"),
        "DP requests/s by region": ("traffic", "down_bad"),
    },
}


@pytest.mark.parametrize("dash", sorted(EXPECT))
def test_kinds_and_directions(dash):
    sigs = by_title(dash)
    got = {p: (_find(sigs, p).kind, _find(sigs, p).direction) for p in EXPECT[dash]}
    assert got == EXPECT[dash]


@pytest.mark.parametrize("dash", DASHBOARDS)
def test_nothing_is_held_for_review_and_no_threshold_conflicts(dash):
    sigs = signals(dash)
    assert [s.title for s in sigs if s.needs_review] == []
    assert [s.title for s in sigs if (s.threshold or {}).get("conflict")] == []


def test_drop_retry_and_ejection_lines_are_used_by_detection():
    sigs = by_title("egress-data-plane-a")
    for p in ("Upstream retries/s", "Outlier ejections/min", "Qdisc TBF drops/s",
              "Qdisc TBF overlimits/s"):
        meta = _find(sigs, p).to_meta()
        assert meta.sev2 is not None and meta.threshold_direction == "up", p


def test_4xx_is_client_errors_weighted_below_5xx():
    cp = by_title("egress-control-plane-a")
    assert _find(cp, "API 4xx/s").client_errors and _find(cp, "API 4xx/s").to_meta().client_errors
    assert not _find(cp, "API 5xx/s").client_errors
    assert _find(by_title("egress-data-plane-b"), "4xx ratio").client_errors


def test_informational_panels():
    hosts = by_title("egress-hosts")
    assert _find(hosts, "Top 10 containers by connections").informational
    assert _find(by_title("egress-control-plane-b"), "Managed resources").informational


def test_colours_win_over_the_kind_default_for_bad_event_counters():
    dash = load("egress-data-plane-a")
    panel = next(p for p in _panels(dash) if p.get("title", "").startswith("Upstream retries"))
    panel["title"] = "Upstream things/s per host"        # the name no longer says "retries"
    tgt = panel["targets"][0]
    tgt["expr"] = tgt["expr"].replace("upstream_rq_retry", "upstream_rq_thing")
    sig = next(s for s in gi.import_dashboard(dash).signals
               if s.panel_title.startswith("Upstream things"))
    assert sig.threshold["conflict"]                   # nothing says bad event: still held
    panel["title"] = "Upstream things dropped/s per host"
    sig = next(s for s in gi.import_dashboard(dash).signals
               if s.panel_title.startswith("Upstream things"))
    assert sig.kind == "saturation" and not (sig.threshold or {}).get("conflict")


def _panels(dash):
    out = []
    for p in dash.get("panels") or []:
        out.append(p)
        out += p.get("panels") or []
    return out


# --- severity and health weigh 4xx below 5xx --------------------------------------------------

def test_client_error_findings_and_budget_weigh_less():
    from dataclasses import replace

    from boss_engine.vigil.detect import detect
    from boss_engine.vigil.health import compute_health

    from . import synth

    c = synth.injected("error_burst", 3, ratio=0.012, dur_min=45)   # under a page-level burn
    server = detect([c.series], baseline=[c.baseline])
    meta = replace(c.series.meta, client_errors=True)
    client = detect([c.series.copy(meta=meta)], baseline=[c.baseline.copy(meta=meta)])
    s_sev = max(f.severity for f in server if f.kind == "anomaly")
    c_sev = max(f.severity for f in client if f.kind == "anomaly")
    assert c_sev < s_sev
    unit = compute_health([c.series.copy(meta=meta)], []).units[0]
    assert unit.availability_source is None            # 4xx is never (un)availability


# --- alert rules through the MCP source -----------------------------------------------------

class _FakeMcp:
    """alerting_rules_read as mcp-grafana answers it: list (summaries), get (full rule)."""

    def __init__(self, granted=True):
        self.fx = json.loads((FIX / "alert_rules_mcp.json").read_text())
        self.granted = granted
        self.calls = []

    def __call__(self, tool, args):
        from boss_engine.vigil.sources.base import SourceAuthError

        self.calls.append((tool, dict(args)))
        if not self.granted:
            raise SourceAuthError("Vigil Validator needs a reviewed, allowed read grant for "
                                  f"{tool}.")
        assert tool == "alerting_rules_read"
        if args["operation"] == "list":
            return self.fx["list"]
        return self.fx["get"][args["rule_uid"]]


def _source(fake):
    from boss_engine.vigil.sources.governed_mcp import GovernedSource
    from boss_engine.vigil.sources.grafana_mcp import GrafanaMcpProfile

    src = GovernedSource.__new__(GovernedSource)
    src.profile = GrafanaMcpProfile({"datasource_uid": "vm"})
    src._read = fake
    return src


def test_alert_rules_are_read_through_alerting_rules_read_and_set_lines():
    fake = _FakeMcp()
    got = _source(fake).fetch_alert_rules(dashboard_uid="egress-data-plane-a")
    assert got["listed"] == 46 and got["for_dashboard"] == len(got["rules"]) > 0
    assert fake.calls[0] == ("alerting_rules_read", {"operation": "list", "limit_alerts": 0})
    assert all(c[1]["operation"] == "get" for c in fake.calls[1:])
    res = gi.import_dashboard(load("egress-data-plane-a"), alert_rules=got)
    assert res.alert_rules["matched"] and not res.alert_rules["unmatched"]
    by = {s.panel_id: s for s in res.signals}
    five = next(s for s in res.signals if s.panel_title.startswith("5xx ratio by region"))
    assert five.threshold["source"] == "alert"
    assert five.threshold["sev2"] == 5 and five.threshold["sev3"] == 1
    assert five.threshold["persistence_by_sev"] == {"sev2": 300, "sev3": 600}
    assert five.threshold["persistence_s"] == 300
    assert by


def test_every_dashboard_matches_its_own_alert_rules():
    fake = _FakeMcp()
    src = _source(fake)
    matched = 0
    for dash in DASHBOARDS:
        rules = src.fetch_alert_rules(dashboard_uid=dash)
        res = gi.import_dashboard(load(dash), alert_rules=rules)
        assert not res.alert_rules["unmatched"], dash
        matched += len({m["uid"] for m in res.alert_rules["matched"]})
    assert matched == 46


def test_an_ungranted_rules_tool_is_reported_and_the_import_carries_on():
    from boss_engine.vigil.tasks import _alert_rules

    rules, note = _alert_rules(_source(_FakeMcp(granted=False)), "egress-data-plane-a")
    assert rules is None and "grant" in note


# --- the source Test's window ---------------------------------------------------------------

def test_source_test_window_defaults_to_the_last_hour_and_caps_at_24h():
    from boss_engine.vigil.sources_config import SourceConfigError, test_window

    now = 1_764_460_800 + 1234
    st, e, step = test_window(now=now)
    assert e - st == 3600 and step == 60 and e <= now
    st, e, step = test_window("2026-11-30T00:00:00Z", "2026-11-30T12:00:00Z")
    assert e - st == 12 * 3600 and (e - st) / step <= 1440
    with pytest.raises(SourceConfigError, match="24 hours"):
        test_window(0, 25 * 3600)
    with pytest.raises(SourceConfigError, match="before"):
        test_window(100, 50)
    assert np.isfinite(step)


# --- status classes: a combined 4xx|5xx panel is never down-weighted -------------------------

def test_a_combined_4xx_5xx_panel_is_full_weight_errors():
    sigs = by_title("combined-status-classes")
    for title in ("API errors/s (4xx + 5xx)", "Bad responses/s"):
        s = _find(sigs, title)
        assert s.kind == "errors" and not s.client_errors, title
    assert _find(sigs, "Client errors/s").client_errors


def test_429_is_throttling_and_401_403_keep_full_weight():
    sigs = by_title("combined-status-classes")
    assert _find(sigs, "Throttled requests/s").kind == "saturation"
    auth = _find(sigs, "Auth rejections/s")
    assert auth.kind == "errors" and not auth.client_errors


def test_a_percentage_of_bad_events_has_no_error_budget():
    assert _find(by_title("combined-status-classes"), "TCP retransmits %").kind == "saturation"


def test_a_sev_number_in_the_title_is_not_a_5xx_class():
    c = gi.classify("Queue depth (Sev2 > 500, Sev3 > 100)", "sum(queue_depth)", "short",
                    "prometheus")
    assert c.kind != "errors"
