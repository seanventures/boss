"""The seeded Vigil demo fleet: generation, labels, its dashboard, and (with a test database)
loading through BOSS's metric floor and reading back through promql_lite."""
from __future__ import annotations

import json

import numpy as np
import pytest

from boss_engine.services import promql_lite as pq
from boss_engine.vigil import grafana_import as gi
from boss_engine.vigil.demo import demo_dashboard, export_labels, fleet, plan, regions_catalogue
from boss_engine.vigil.sources.base import SignalQuery
from boss_engine.vigil.sources.floor import evaluate_range

END = 1_765_411_200          # a Thursday 00:00 UTC, step-aligned


def _signals():
    return {s.id: s for s in gi.import_dashboard(demo_dashboard()).signals}


def test_catalogue_has_12_regions_in_three_groups():
    cat = regions_catalogue()
    assert len(cat) == 12
    groups = {g for r in cat for g in r["groups"]}
    assert {"Big-6", "Frontier", "Standard"} <= groups
    assert sum(1 for r in cat if "Big-6" in r["groups"]) == 6
    assert abs(sum(r["traffic_weight"] for r in cat) - 1) < 0.01


def test_demo_dashboard_imports_cleanly_and_labels_name_its_signals():
    res = gi.import_dashboard(demo_dashboard())
    sig = {s.id: s for s in res.signals}
    assert not res.needs_review and res.region_variable == "region"
    assert {s.plane for s in res.signals if s.id.startswith(("data", "control"))} == {"data", "control"}
    assert sig[fleet.SIG_DATA_P99].quantile == 0.99
    kinds = {s.kind for s in res.signals}
    assert kinds == {"traffic", "errors", "latency", "availability", "saturation"}
    p = plan(END)
    assert {lab.signal for lab in p.labels} <= set(sig)
    types = {lab.type for lab in p.labels}
    assert types == {"memory_leak", "error_burst", "traffic_drop", "scrape_gap", "pattern_shift",
                     "latency_spike"}
    leak_regions = {lab.region for lab in p.labels if lab.type == "memory_leak"}
    assert len(leak_regions) == 4
    assert [lab.expected for lab in p.labels if lab.type == "scrape_gap"] == ["reject"]
    # incidents are in the final week; four clean weeks before them
    assert min(lab.start for lab in p.labels) >= END - 7 * fleet.DAY


def test_generation_is_deterministic_and_realistic():
    p = plan(END, regions=("na-east-1",), services=("nginx-edge",))
    a = fleet.generate(p, "na-east-1", "nginx-edge")
    b = fleet.generate(p, "na-east-1", "nginx-edge")
    assert all(np.array_equal(x.v, y.v, equal_nan=True) for x, y in zip(a, b))
    assert len(a[0].t) == 5 * 7 * 288 and a[0].t[-1] == END
    ok = a[0].v
    # a counter: monotonic except one restart reset at the release
    d = np.diff(ok[~np.isnan(ok)])
    assert (d < 0).sum() == 1
    buckets = [s for s in a if s.name.endswith("_bucket")]
    last = [s.v[-1] for s in buckets]
    assert last == sorted(last) and buckets[-1].labels["le"] == "+Inf"


def _store(p):
    st = pq.Store()
    for r in p.regions:
        for s in p.services:
            for raw in fleet.generate(p, r, s):
                ok = ~np.isnan(raw.v)
                st.add({**raw.labels, "__name__": raw.name, "service": s},
                       list(zip((raw.t[ok] * 1000).tolist(), raw.v[ok].tolist())))
    return st


def _eval(st, sid, region, service, start, end):
    from boss_engine.vigil.sources.base import expand_variables

    expr = expand_variables(_signals()[sid].query, {"region": region, "service": service},
                            step_s=300, scrape_interval_s=300)
    (labels, pts), = evaluate_range(expr, st, start, end, 300).values()
    return np.array([v for _t, v in pts]), np.array([t for t, _v in pts])


@pytest.mark.parametrize("lab_id,factor", [
    ("payments-p99-na-east-1", 4.0),          # p99 at least 4x inside the window
    ("checkout-5xx-eu-central-1", 10.0),      # 5xx ratio at least 10x
    ("auth-traffic-drop-ap-east-1", 0.6),     # traffic below 60% of before
])
def test_injected_incidents_are_visible_through_promql(lab_id, factor):
    lab = next(lab for lab in plan(END).labels if lab.id == lab_id)
    p = plan(END, regions=(lab.region,), services=(lab.service,))
    st = _store(p)
    v, t = _eval(st, lab.signal, lab.region, lab.service, lab.start - 3 * 3600, lab.end + 3 * 3600)
    inside = np.nanmedian(v[(t >= lab.start + 1200) & (t < lab.end)])
    before = np.nanmedian(v[t < lab.start - 1800])
    assert (inside >= before * factor) if factor > 1 else (inside <= before * factor), (inside, before)


def test_memory_leak_grows_and_scrape_gap_is_missing_data():
    labs = {lab.id: lab for lab in plan(END).labels}
    leak, gap = labs["leak-eu-west-1"], labs["edge-scrape-gap-na-west-1"]
    p = plan(END, regions=("eu-west-1", "na-west-1"), services=("nginx-edge",))
    st = _store(p)
    v, t = _eval(st, fleet.SIG_MEMORY, "eu-west-1", "nginx-edge", leak.start - 86400, END)
    assert np.nanmedian(v[t > END - 6 * 3600]) > 1.5 * np.nanmedian(v[t < leak.start])
    v, t = _eval(st, fleet.SIG_DATA_TRAFFIC, "na-west-1", "nginx-edge", gap.start - 3600, gap.end + 3600)
    assert len(t) < (gap.end - gap.start + 7200) // 300 + 1        # steps with no answer at all


def test_labels_export_document(tmp_path):
    out = tmp_path / "labels.json"
    doc = export_labels(END, str(out))
    assert json.loads(out.read_text()) == doc
    assert doc["schema"] == "vigil_demo_labels.v1" and doc["dashboard_uid"] == "vigil-demo-fleet"
    assert doc["end"] == END and len(doc["labels"]) == 9


# --------------------------------------------------------------------------- #
# Through the database (runs under ~/boss-ops/testdb.sh)
# --------------------------------------------------------------------------- #


@pytest.fixture()
def pg():
    from tests._obs_seed import pg_engine, project

    eng = pg_engine()
    with eng.begin() as c:
        pid = project(c)
    return eng, pid


def test_load_demo_through_the_floor_and_read_back_with_promql(pg):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text

    from boss_engine.services import monitoring as mon
    from boss_engine.vigil.demo import demo_source, load_demo, loaded_end
    from boss_engine.vigil.sources.discovery import discover_regions

    eng, pid = pg
    lab = next(lab for lab in plan(END).labels if lab.id == "payments-p99-na-east-1")
    m = load_demo(eng, pid, end=END, weeks=1, regions=("na-east-1", "eu-west-1"),
                  services=("payments-db", "auth-api"))
    assert m["series"] == 2 * 2 * 13 and m["points"] > 0
    assert loaded_end(eng, pid) == END
    src = demo_source(eng, pid)
    assert discover_regions(src, "region", 'http_requests_total{vigil_demo="1"}') == \
        ["eu-west-1", "na-east-1"]
    assert src.label_values("service") == ["auth-api", "payments-db"]

    sig = _signals()[fleet.SIG_DATA_P99]
    sq = SignalQuery(id=sig.id, query=sig.query, meta=sig.to_meta(),
                     variables={"region": "$__all", "service": "$__all"})
    got = src.query_range(sq, lab.start - 3 * 3600, lab.end + 3 * 3600, 300,
                          dims={"service": "payments-db"})
    assert sorted(s.key.region for s in got) == ["eu-west-1", "na-east-1"]
    na = next(s for s in got if s.key.region == "na-east-1")
    assert na.key.service == "payments-db" and na.meta.quantile == 0.99
    inside = np.nanmedian(na.v[(na.t >= lab.start + 1200) & (na.t < lab.end)])
    before = np.nanmedian(na.v[na.t < lab.start - 1800])
    assert inside > 4 * before

    # the floor's 7-day prune spares the demo series
    with eng.begin() as c:
        mon.prune(c, datetime.fromtimestamp(END, tz=timezone.utc) + timedelta(days=30))
        left = c.execute(text("SELECT count(*) FROM metric_points p JOIN metric_series s "
                              "ON s.id = p.series_id WHERE s.project_id = :p"), {"p": pid}).scalar()
    assert left == m["points"]
