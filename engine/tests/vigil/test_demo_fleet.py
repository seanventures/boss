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
    assert {"Highest traffic", "Newest regions", "All other regions"} <= groups
    assert sum(1 for r in cat if "Highest traffic" in r["groups"]) == 6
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


def test_weeks_are_bounded():
    from boss_engine.vigil.demo import load_demo

    with pytest.raises(ValueError, match="1..8"):
        load_demo(lambda: None, "p", weeks=9)
    with pytest.raises(ValueError):
        load_demo(lambda: None, "p", weeks=0)


def test_stamp_drops_the_demo_label():
    from boss_engine.services import monitoring as mon

    svc = {"id": "svc_1", "name": "api", "environment": "production"}
    out = mon.stamp({"__name__": "up", "vigil_demo": "1", "x": "y"}, project_id="p", svc=svc)
    assert "vigil_demo" not in out and out["x"] == "y"


def test_an_ingest_carrying_the_demo_label_is_pruned_like_any_other(pg):
    """A sender cannot keep data forever by labelling it vigil_demo: remote write strips the
    label, and even a series on the demo's own service name without the loader's flag is
    pruned at 7 days."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text

    from boss_engine.config import get_settings
    from boss_engine.services import metric_ingest as mi
    from boss_engine.services import monitoring as mon

    eng, pid = pg
    old = datetime.fromtimestamp(END, tz=timezone.utc) - timedelta(days=20)
    t_ms = int(old.timestamp() * 1000)
    raw = mi.encode_remote_write([
        ({"__name__": "http_requests_total", "service": "nginx-edge", "environment": "vigil-demo",
          "vigil_demo": "1", "region": "na-east-1"}, [(t_ms, 1.0), (t_ms + 60_000, 2.0)])])
    with eng.begin() as c:
        made = mon.create_source(c, pid, kind="remote_write", name="rw", actor="usr_t")
        src = mon.authenticate(c, headers={"Authorization": f"Bearer {made['token']}"}, raw=b"x",
                               kinds=("remote_write",))
        mi.ingest_remote_write(c, get_settings(), src, raw, content_encoding="snappy", now=old)
        labels = c.execute(text("SELECT labels FROM metric_series WHERE project_id = :p"),
                           {"p": pid}).scalars().all()
        assert labels and all("vigil_demo" not in (lab if isinstance(lab, dict) else json.loads(lab))
                              for lab in labels)
        # even written straight to the floor with the label, an unflagged service is pruned
        svc = mon.find_or_create_service(c, pid, "auth-api", "vigil-demo")
        mon.write_points(c, pid, svc, [({"__name__": "up", "vigil_demo": "1"}, old, 1.0)], now=old)
        mon.prune(c, old + timedelta(days=8))
        left = c.execute(text("SELECT count(*) FROM metric_points p JOIN metric_series s "
                              "ON s.id = p.series_id WHERE s.project_id = :p"), {"p": pid}).scalar()
    assert left == 0


def test_a_reload_replaces_the_previous_demo(pg):
    from sqlalchemy import text

    from boss_engine.vigil.demo import load_demo, loaded_end

    eng, pid = pg
    first = load_demo(eng, pid, end=END, weeks=1, regions=("af-south-1", "me-central-1"),
                      services=("auth-api",))
    second = load_demo(eng, pid, end=END + 86400, weeks=1, regions=("af-south-1",),
                       services=("auth-api",))
    # Only what the new demo no longer has goes: me-central-1's series (half of the first load).
    assert second["complete"] and second["removed_series"] == first["series"] // 2
    with eng.begin() as c:
        regions = c.execute(text("SELECT DISTINCT labels->>'region' FROM metric_series "
                                 "WHERE project_id = :p"), {"p": pid}).scalars().all()
        oldest = c.execute(text("SELECT min(p.t) FROM metric_points p JOIN metric_series s "
                                "ON s.id = p.series_id WHERE s.project_id = :p"), {"p": pid}).scalar()
    assert regions == ["af-south-1"]
    assert int(oldest.timestamp()) == second["start"]
    assert loaded_end(eng, pid) == END + 86400


def test_a_reload_cut_short_resumes_and_the_demo_stays_readable(pg, monkeypatch):
    """The acceptance blocker: a reload that outlived its lease wiped the series on every retry
    and dead-lettered. Now a load cut short (here: the worker dies after two region/service
    pairs) keeps what it wrote, the previous demo stays readable throughout, and the next call
    carries on from the checkpoint at the same window and completes."""
    from sqlalchemy import text

    from boss_engine.vigil.demo import load as L

    eng, pid = pg
    regs, svcs = ("af-south-1", "me-central-1"), ("auth-api", "payments-db")

    def series():
        with eng.begin() as c:
            return c.execute(text("SELECT count(*) FROM metric_series WHERE project_id = :p"),
                             {"p": pid}).scalar()

    first = L.load_demo(eng, pid, end=END, weeks=1, regions=regs, services=svcs)
    full = series()
    assert first["complete"] and full == first["series"] > 0

    real, calls = L.fleet.generate, {"n": 0}

    def dies_after_two(p, region, service):
        calls["n"] += 1
        if calls["n"] > 2:
            raise RuntimeError("worker lost its lease")
        return real(p, region, service)

    monkeypatch.setattr(L.fleet, "generate", dies_after_two)
    with pytest.raises(RuntimeError):
        L.load_demo(eng, pid, weeks=1, regions=regs, services=svcs)
    assert series() == full                      # nothing wiped: readers still see the demo
    monkeypatch.setattr(L.fleet, "generate", real)
    # A pass that runs out of time stops cleanly, still with everything readable.
    import time

    paused = L.load_demo(eng, pid, weeks=1, regions=regs, services=svcs,
                         deadline=time.monotonic() - 1)
    assert paused["complete"] is False and paused["written"] == 2 and paused["of"] == 4
    assert series() == full
    done = L.load_demo(eng, pid, weeks=1, regions=regs, services=svcs)
    assert done["complete"] and done["resumed"] == 2 and done["series"] == full
    assert done["end"] == paused["end"]          # the same window, carried by the checkpoint
    with eng.begin() as c:
        oldest = c.execute(text("SELECT min(p.t) FROM metric_points p JOIN metric_series s "
                                "ON s.id = p.series_id WHERE s.project_id = :p"),
                           {"p": pid}).scalar()
        left = c.execute(text("SELECT count(*) FROM monitored_services WHERE project_id = :p "
                              "AND onboarding ? 'vigil_demo_load'"), {"p": pid}).scalar()
    assert int(oldest.timestamp()) == done["start"]   # the old window's points are gone
    assert left == 0                                  # the checkpoint is closed


def test_getting_started_shows_a_reload_not_a_stale_dead_letter(pg):
    """A load that died and was then finished by a later run reads as the later run; a load
    under way over a loaded demo reads as a reload, with its progress."""
    import uuid
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text

    from boss_engine.vigil import operations as ops_mod
    from boss_engine.vigil.demo import load as L

    eng, pid = pg
    L.load_demo(eng, pid, end=END, weeks=1, regions=("af-south-1",), services=("auth-api",))
    t0 = datetime(2026, 12, 12, 22, 0, tzinfo=timezone.utc)
    with eng.begin() as c:
        c.execute(text("UPDATE projects SET project_type = 'operations' WHERE id = :p"), {"p": pid})
        from boss_engine.vigil import tasks

        tasks.ensure_workflow(c, pid, ops_mod.DEMO_KEY)
        wd, wv = c.execute(text("SELECT id, active_version_id FROM workflow_definitions "
                                "WHERE project_id = :p AND workflow_key = :k"),
                           {"p": pid, "k": ops_mod.DEMO_KEY}).first()

        def run(status, at):
            rid = f"wfr_{uuid.uuid4().hex[:12]}"
            c.execute(text("INSERT INTO workflow_runs (id, project_id, workflow_definition_id, "
                           "workflow_version_id, actor, status, created_at, updated_at) VALUES "
                           "(:i, :p, :d, :v, 'test', :s, :t, :t)"),
                      {"i": rid, "p": pid, "d": wd, "v": wv, "s": status, "t": at})
            return rid

        dead = run("deadlettered", t0)
        good = run("completed", t0 + timedelta(minutes=10))
        got = ops_mod.demo_state(c, pid)
        assert got["load_run"]["workflow_run_id"] == good and got["reloading"] is False
        going = run("running", t0 + timedelta(minutes=20))
        c.execute(text("UPDATE monitored_services SET onboarding = jsonb_set(onboarding, "
                       "'{vigil_demo_load}', CAST(:v AS jsonb)) WHERE project_id = :p "
                       "AND onboarding->>'vigil_demo' = 'true'"),
                  {"p": pid, "v": '{"sig": "1:af-south-1,me-central-1:auth-api", "end": 1, '
                                  '"done": ["af-south-1"]}'})
        got = ops_mod.demo_state(c, pid)
        assert got["load_run"]["workflow_run_id"] == going and got["reloading"] is True
        assert got["progress"] == {"written": 1, "of": 2} and got["loaded"]
        assert dead not in (got["load_run"]["workflow_run_id"],)
