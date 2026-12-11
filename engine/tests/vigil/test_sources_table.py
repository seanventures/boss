"""Vigil table sources: CSV / Parquet upload with a column mapping, and a read-only SQL query."""
from __future__ import annotations

import io

import numpy as np
import pytest

from boss_engine.vigil.series import SignalMeta
from boss_engine.vigil.sources.base import SignalQuery, SourceBadQuery
from boss_engine.vigil.sources.discovery import discover_regions
from boss_engine.vigil.sources.table import ColumnMapping, SqlTableSource, TableSource, parse_ts

T0 = 1_765_000_200
CSV = (
    "ts,metric,dc,app,val,n\n"
    f"{T0},latency_p99,eu-west-1,api,0.20,100\n"
    f"{T0 + 60},latency_p99,eu-west-1,api,0.40,50\n"
    f"{T0 + 300},latency_p99,eu-west-1,api,0.30,80\n"
    f"{T0},latency_p99,na-east-1,api,0.10,10\n"
    f"{T0},rps,eu-west-1,api,12,\n"
    "2025-12-06T05:55:00Z,latency_p99,na-east-1,api,0.5,7\n"
).encode()
MAP = ColumnMapping(timestamp="ts", value="val", dimensions={"region": "dc", "service": "app"},
                    signal="metric", volume="n")


def test_csv_upload_buckets_onto_the_grid_with_volume():
    src = TableSource.from_upload(CSV, "data.csv", MAP, meta=SignalMeta(kind="latency", quantile=0.99))
    got = src.query_range(SignalQuery(id="p99", query="latency_p99", meta=src.meta), T0, T0 + 600, 300)
    assert [s.key.region for s in got] == ["eu-west-1", "na-east-1"]
    eu = got[0]
    assert eu.key.service == "api" and eu.key.signal == "p99"
    assert eu.v[0] == pytest.approx(0.30) and eu.v[1] == pytest.approx(0.30) and np.isnan(eu.v[2])
    assert eu.volume[0] == 150 and eu.volume[1] == 80
    only = src.query_range(SignalQuery(id="p99", query="latency_p99"), T0, T0 + 600, 300,
                           dims={"region": "na-east-1"})
    assert len(only) == 1 and only[0].v[0] == pytest.approx(0.10)
    assert only[0].v[1] == pytest.approx(0.5)          # the ISO-timestamped row
    assert src.signals() == ["latency_p99", "rps"]
    assert discover_regions(src, "region") == ["eu-west-1", "na-east-1"]


def test_parquet_upload_matches_csv():
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq

    table = pa.table({"timestamp": [T0 * 1000, (T0 + 300) * 1000], "value": [1.0, 2.0],
                      "region": ["r1", "r1"]})
    buf = io.BytesIO()
    pq.write_table(table, buf)
    src = TableSource.from_upload(buf.getvalue(), "x.parquet",
                                  ColumnMapping(dimensions={"region": "region"}, agg="sum"))
    got = src.query_range(SignalQuery(id="s"), T0, T0 + 300, 300)
    assert got[0].v.tolist() == [1.0, 2.0] and got[0].key.region == "r1"


def test_mapping_errors_are_bad_queries():
    with pytest.raises(SourceBadQuery, match="nope"):
        TableSource.from_csv(CSV, ColumnMapping(timestamp="nope", value="val"))
    with pytest.raises(SourceBadQuery):
        ColumnMapping(agg="median")
    with pytest.raises(SourceBadQuery):
        TableSource.from_parquet(b"not parquet", ColumnMapping())


def test_timestamps_in_any_unit():
    assert parse_ts(T0) == T0 and parse_ts(T0 * 1000) == T0 and parse_ts(T0 * 10**9) == T0
    assert parse_ts("2025-12-06T05:50:00Z") == T0 and parse_ts("2025-12-06T05:50:00") == T0
    assert np.isnan(parse_ts("yesterday"))


def test_sql_source_refuses_other_dialects_and_non_selects():
    from sqlalchemy import create_engine

    lite = create_engine("sqlite://", future=True)
    with pytest.raises(SourceBadQuery, match="only Postgres"):
        SqlTableSource(lite, "SELECT 1", ColumnMapping())
    pg = create_engine("postgresql+psycopg://u@db.example.com/warehouse", future=True)
    with pytest.raises(SourceBadQuery):
        SqlTableSource(pg, "DELETE FROM m", ColumnMapping())
    with pytest.raises(SourceBadQuery):
        SqlTableSource(pg, "SELECT 1; DROP TABLE m", ColumnMapping())


def test_sql_source_refuses_bosss_own_database():
    from types import SimpleNamespace

    from sqlalchemy import create_engine

    own = SimpleNamespace(database_url="postgresql://boss@db.example.com:5432/boss")
    same = create_engine("postgresql+psycopg://reader@DB.example.com/boss", future=True)
    with pytest.raises(SourceBadQuery, match="own database"):
        SqlTableSource(same, "SELECT 1", ColumnMapping(), settings=own)
    other = create_engine("postgresql+psycopg://reader@db.example.com/warehouse", future=True)
    SqlTableSource(other, "SELECT 1", ColumnMapping(), settings=own)


def test_sql_source_streams_read_only_with_a_timeout_and_cap():
    """Against a real Postgres (the test server's maintenance database, not BOSS's own)."""
    import os

    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    url = os.environ.get("BOSS_TEST_DATABASE_URL", "")
    if not url.startswith("postgres"):
        pytest.skip("needs BOSS_TEST_DATABASE_URL")
    u = make_url(url).set(database="postgres")
    if u.drivername == "postgresql":
        u = u.set(drivername="postgresql+psycopg")
    eng = create_engine(u, future=True)
    boss = make_url(url).set(drivername="postgresql+psycopg")
    with pytest.raises(SourceBadQuery, match="own database"):
        SqlTableSource(create_engine(boss, future=True), "SELECT 1", ColumnMapping())
    # aliases the URL check cannot see: refused on the connection, before the query runs
    for host in ("localhost", "LOCALHOST", "127.0.0.1", "localhost."):
        with pytest.raises(SourceBadQuery, match="own database"):
            src = SqlTableSource(create_engine(boss.set(host=host), future=True),
                                 "SELECT 0 AS timestamp, 1.0 AS value", ColumnMapping())
            src.query_range(SignalQuery(id="s"), 0, 10, 10)
    sql = ("SELECT ts, region, v FROM (VALUES (:t0, 'r1', 1.0), (:t1, 'r1', 3.0), (:t0, 'r2', 5.0)) "
           "AS m(ts, region, v) WHERE ts >= :start AND ts <= :end")
    src = SqlTableSource(eng, sql, ColumnMapping(timestamp="ts", value="v",
                                                 dimensions={"region": "region"}),
                         params={"t0": T0, "t1": T0 + 300})
    got = src.query_range(SignalQuery(id="s"), T0, T0 + 300, 300)
    assert [s.key.region for s in got] == ["r1", "r2"]
    assert got[0].v.tolist() == [1.0, 3.0] and got[1].v[0] == 5.0 and np.isnan(got[1].v[1])
    assert src.label_values("region") == ["r1", "r2"]
    probe = SqlTableSource(eng, "SELECT 0 AS timestamp, "
                           "(current_setting('transaction_read_only') = 'on')::int AS ro, "
                           "(current_setting('statement_timeout') = '2min')::int AS value",
                           ColumnMapping(), )
    assert probe.query_range(SignalQuery(id="s"), 0, 0, 10)[0].v[0] == 1.0   # 120 s timeout
    ro = SqlTableSource(eng, "SELECT 0 AS timestamp, "
                        "(current_setting('transaction_read_only') = 'on')::int AS value",
                        ColumnMapping())
    assert ro.query_range(SignalQuery(id="s"), 0, 0, 10)[0].v[0] == 1.0      # read-only
    capped = SqlTableSource(eng, "SELECT g AS timestamp, 1.0 AS value FROM generate_series(1, 50) g",
                            ColumnMapping(), row_cap=10)
    with pytest.raises(SourceBadQuery, match="more than 10 rows"):
        capped.query_range(SignalQuery(id="s"), 0, 100, 10)
    slow = SqlTableSource(eng, "SELECT pg_sleep(2) AS timestamp, 1 AS value", ColumnMapping())
    slow.TIMEOUT_S = 1
    from boss_engine.vigil.sources.base import SourceTimeout
    with pytest.raises(SourceTimeout):
        slow.query_range(SignalQuery(id="s"), 0, 10, 10)


def test_a_stale_cached_fingerprint_is_rechecked_against_the_live_one(monkeypatch):
    """BOSS's Postgres restarted: the cache holds the old start time; the target matches the
    new one. The target is re-checked against BOSS's live fingerprint and refused."""
    from types import SimpleNamespace

    from boss_engine.vigil.sources import table

    settings = SimpleNamespace(database_url="postgresql://boss@boss-db.example.com/boss")
    live = ("2026-12-11T09:00:00.000001+00:00", "boss")
    reads = []

    def fake_read(c):
        reads.append(1)
        return live
    monkeypatch.setattr(table, "server_fingerprint", fake_read)

    class _Eng:
        def connect(self):
            class _C:
                def __enter__(s):
                    return s

                def __exit__(s, *a):
                    return False
            return _C()
    import boss_engine.db as db
    monkeypatch.setattr(db, "get_engine", lambda s: _Eng())
    monkeypatch.setitem(table._BOSS_FINGERPRINTS, settings.database_url,
                        ("2026-12-10T08:00:00.000001+00:00", "boss"))     # before the restart
    assert table.is_boss_fingerprint(live, settings) is True
    assert reads == [1]                                                  # one live re-read
    assert table._BOSS_FINGERPRINTS[settings.database_url] == live       # cache refreshed
    assert table.is_boss_fingerprint(("2026-12-11T09:00:00.000001+00:00", "warehouse"),
                                     settings) is False


def test_the_source_opener_ignores_proxy_environment(monkeypatch):
    import urllib.request

    from boss_engine.vigil.sources import base

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.com:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:3128")
    monkeypatch.setattr(base, "_OPENER_CACHE", None)
    opener = base._opener()
    # without the empty ProxyHandler, build_opener adds a default one that reads these vars
    assert not any(isinstance(h, urllib.request.ProxyHandler) and h.proxies
                   for h in opener.handlers)
    assert urllib.request.build_opener().handlers and any(
        isinstance(h, urllib.request.ProxyHandler) and h.proxies
        for h in urllib.request.build_opener().handlers)       # the default would proxy
