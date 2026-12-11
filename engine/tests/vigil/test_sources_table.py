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


def test_sql_source_reads_one_select_with_binds():
    from sqlalchemy import create_engine, text

    eng = create_engine("sqlite://", future=True)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE m (ts INTEGER, region TEXT, v REAL)"))
        c.execute(text("INSERT INTO m VALUES (:t, 'r1', 1.0), (:t2, 'r1', 3.0), (:t, 'r2', 5.0)"),
                  {"t": T0, "t2": T0 + 300})
    src = SqlTableSource(eng, "SELECT ts, region, v FROM m WHERE ts >= :start AND ts <= :end",
                         ColumnMapping(timestamp="ts", value="v", dimensions={"region": "region"}))
    got = src.query_range(SignalQuery(id="s"), T0, T0 + 300, 300)
    assert [s.key.region for s in got] == ["r1", "r2"]
    assert got[0].v.tolist() == [1.0, 3.0] and got[1].v[0] == 5.0 and np.isnan(got[1].v[1])
    assert src.label_values("region") == ["r1", "r2"]
    with pytest.raises(SourceBadQuery):
        SqlTableSource(eng, "DELETE FROM m", ColumnMapping())
    with pytest.raises(SourceBadQuery):
        SqlTableSource(eng, "SELECT 1; DROP TABLE m", ColumnMapping())
    bad = SqlTableSource(eng, "SELECT nope FROM m", ColumnMapping())
    with pytest.raises(SourceBadQuery):
        bad.query_range(SignalQuery(id="s"), T0, T0 + 300, 300)
