"""The canonical series contract: Parquet bytes, validation and grid helpers."""
from __future__ import annotations

import numpy as np
import pytest

from boss_engine.vigil.series import (
    Series, SeriesKey, SignalMeta, counter_to_rate, from_parquet_bytes, join_history,
    make_series, read_parquet, regularise, reindex, resample, to_parquet_bytes, write_parquet,
)


def _s(sig="lat", region="eu-1", n=12, step=300, vol=True, start=1_764_460_800):
    key = SeriesKey(signal=sig, region=region, service="api", labels=(("route", "/x"),))
    meta = SignalMeta(kind="latency", direction="up_bad", unit="ms", quantile=0.99,
                      min_volume=200.0, plane="data")
    v = np.arange(n, dtype=float)
    v[3] = np.nan
    return make_series(key, meta, step, start + step * np.arange(n), v,
                       np.full(n, 10.0) if vol else None)


class _DictStore:
    def __init__(self):
        self.d = {}

    def put_bytes(self, path, data):
        self.d[path] = bytes(data)

    def get_bytes(self, path):
        return self.d[path]


def test_parquet_round_trip_keeps_values_nan_volume_key_and_meta():
    a, b = _s(), _s(sig="lat2", region="eu-2", n=5, vol=False)
    out = from_parquet_bytes(to_parquet_bytes([a, b]))
    assert [s.key for s in out] == [a.key, b.key]
    assert out[0].meta == a.meta and out[0].step_s == 300
    assert np.array_equal(out[0].t, a.t) and out[0].t.dtype == np.int64
    assert np.array_equal(out[0].v, a.v, equal_nan=True)
    assert np.array_equal(out[0].volume, a.volume)
    assert out[1].volume is None and len(out[1]) == 5


def test_parquet_columns_and_metadata_follow_the_layout():
    import io

    import pyarrow.parquet as pq

    t = pq.read_table(io.BytesIO(to_parquet_bytes([_s(vol=False)])))
    assert t.column_names == ["ts", "value", "volume"]
    assert str(t.schema.field("ts").type) == "int64"
    assert t.column("volume").null_count == 12          # unknown volume is null, not NaN
    assert b"vigil.series" in t.schema.metadata


def test_parquet_goes_through_the_store_byte_interface():
    st = _DictStore()
    write_parquet("collect/eu-1/lat.parquet", [_s()], store=st)
    assert list(st.d) == ["collect/eu-1/lat.parquet"]
    assert read_parquet("collect/eu-1/lat.parquet", store=st)[0].key == _s().key


def test_from_parquet_rejects_foreign_files():
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq

    buf = io.BytesIO()
    pq.write_table(pa.table({"ts": [1]}), buf)
    with pytest.raises(ValueError, match="not a Vigil series file"):
        from_parquet_bytes(buf.getvalue())


def test_validate_rejects_irregular_grids_and_bad_dtypes():
    s = _s()
    s.t = s.t.copy()
    s.t[5] += 1
    with pytest.raises(ValueError, match="regular"):
        s.validate()
    with pytest.raises(ValueError, match="float64"):
        Series(key=_s().key, meta=_s().meta, step_s=300, t=_s().t,
               v=np.arange(12, dtype=np.int64)).validate()


def test_regularise_buckets_irregular_samples_and_leaves_missing_as_nan():
    t = np.array([0, 10, 290, 610, 620, 1500])
    v = np.array([1.0, 3.0, 5.0, 7.0, np.nan, 9.0])
    g, out, _ = regularise(t, v, 300, agg="mean")
    assert list(g) == [0, 300, 600, 900, 1200, 1500]
    assert out[0] == pytest.approx(3.0) and np.isnan(out[1]) and out[2] == 7.0
    assert np.isnan(out[3]) and out[5] == 9.0
    _, mx, _ = regularise(t, v, 300, agg="max")
    assert mx[0] == 5.0
    _, last, _ = regularise(t, v, 300, agg="last")
    assert last[0] == 5.0


def test_counter_to_rate_handles_a_reset_like_prometheus():
    t = np.arange(6) * 60
    v = np.array([100.0, 160.0, 220.0, 30.0, 90.0, np.nan])
    cr = counter_to_rate(t, v)
    assert cr.resets == 1 and cr.reset_ts == [180]
    assert np.isnan(cr.rate[0])
    assert cr.rate[1] == pytest.approx(1.0) and cr.rate[3] == pytest.approx(0.5)
    assert np.isnan(cr.rate[5])
    assert np.all(cr.rate[~np.isnan(cr.rate)] >= 0)      # never a negative rate


def test_resample_coarsens_on_epoch_aligned_buckets_and_sums_volume():
    s = _s(n=12)
    r = resample(s, 900)
    assert r.step_s == 900 and len(r) == 4
    assert r.v[0] == pytest.approx(1.0)            # mean of 0, 1, 2
    assert r.v[1] == pytest.approx(4.5)            # NaN ignored: mean of 4, 5
    assert r.volume[0] == 30.0
    with pytest.raises(ValueError):
        resample(s, 450)


def test_join_history_and_reindex_put_baseline_before_the_report():
    cur = _s(n=6, start=1_000_200)
    base = _s(n=4, start=1_000_200 - 300 * 6)    # leaves a 2-bucket hole
    j, nh = join_history(base, cur)
    assert nh == 6 and len(j) == 12
    assert np.isnan(j.v[4]) and np.isnan(j.v[5])
    assert j.t[nh] == cur.t[0]
    r = reindex(cur, cur.start - 600, cur.end)
    assert len(r) == 8 and np.isnan(r.v[0]) and r.v[2] == 0.0


def test_parquet_batches_preserve_series_across_row_group_boundaries():
    a, b = _s(n=131075), _s(sig="second", vol=False)
    data = to_parquet_bytes([a, b])
    first, second = from_parquet_bytes(data)
    np.testing.assert_equal(first.t, a.t)
    np.testing.assert_equal(first.v, a.v)
    np.testing.assert_equal(first.volume, a.volume)
    np.testing.assert_equal(second.v, b.v)
    assert second.key == b.key and second.volume is None
