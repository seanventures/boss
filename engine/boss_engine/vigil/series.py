"""The canonical time-series contract, Parquet bytes, and grid helpers.

Every source (Prometheus, Grafana, an uploaded table, an MCP tool) produces ``Series``: one
signal for one region/service, on a regular grid of ``step_s`` seconds, with ``NaN`` where a
bucket is missing. Missing is never zero: a data gap must not look like a traffic drop.

Parquet layout (one file per region and signal; a file may hold several series, e.g. one per
service): columns ``ts:int64``, ``value:float64`` and ``volume:float64`` (nullable). The key,
meta, step and the row range of each series are stored as JSON in the file metadata under
``vigil.series``. The functions here turn series into bytes and back; the Vigil store owns where
those bytes live, so nothing in this module opens a path.
"""
from __future__ import annotations

import io
import json
from dataclasses import asdict, dataclass, field
from typing import Literal, Optional, Protocol, Sequence

import numpy as np

Kind = Literal["availability", "latency", "errors", "traffic", "saturation", "queue", "business", "other"]
Direction = Literal["up_bad", "down_bad", "both"]
Plane = Literal["control", "data"]

from .kinds import DIRECTIONS, KINDS, PLANES  # noqa: E402,F401 — the contract's vocabularies

PARQUET_META_KEY = b"vigil.series"
PARQUET_FORMAT_VERSION = 1


@dataclass(frozen=True)
class SeriesKey:
    signal: str                      # signal id from the task's signal set
    region: Optional[str] = None
    service: Optional[str] = None
    labels: tuple[tuple[str, str], ...] = ()   # sorted, extra identifying labels

    def sort_tuple(self) -> tuple:
        """A total order over keys (None sorts first) used for deterministic output."""
        return (self.signal, self.region or "", self.service or "", self.labels)

    def label(self, name: str) -> Optional[str]:
        for k, v in self.labels:
            if k == name:
                return v
        return None

    def to_dict(self) -> dict:
        return {"signal": self.signal, "region": self.region, "service": self.service,
                "labels": [list(p) for p in self.labels]}

    @classmethod
    def from_dict(cls, d: dict) -> "SeriesKey":
        labels = tuple(sorted((str(k), str(v)) for k, v in (d.get("labels") or ())))
        return cls(signal=str(d["signal"]), region=d.get("region"), service=d.get("service"),
                   labels=labels)


@dataclass(frozen=True)
class SignalMeta:
    kind: Kind = "other"
    direction: Direction = "both"
    unit: Optional[str] = None
    counter: bool = False            # monotonic counter (rate applied at collect)
    plane: Optional[Plane] = None
    quantile: Optional[float] = None # 0.95 / 0.99 for latency
    min_volume: Optional[float] = None  # e.g. min requests per bucket for latency
    # Static lines from the team's dashboard or alert rules (DESIGN-team-packs §6), in the
    # signal's own unit. ``threshold_direction`` is "up" (higher is bad) or "down";
    # ``threshold_persistence_s`` is an alert rule's ``for:`` (None = the noise profile's rule).
    sev2: Optional[float] = None
    sev3: Optional[float] = None
    threshold_direction: Optional[str] = None
    threshold_persistence_s: Optional[int] = None
    # 4xx: the caller's mistake. Weighed below server errors in severity and never read as
    # (un)availability.
    client_errors: bool = False
    # A context panel (top-N, inventory counts: grafana_import ``informational``): its
    # statistical windows are context, never a problem; a line drawn on it still counts.
    informational: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "SignalMeta":
        allowed = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in allowed})


@dataclass
class Series:
    key: SeriesKey
    meta: SignalMeta
    step_s: int
    t: np.ndarray      # int64 epoch seconds, ascending, regular grid
    v: np.ndarray      # float64, NaN = missing
    volume: Optional[np.ndarray] = None  # request counts per bucket when known

    # -- conveniences (not part of the stored contract) ---------------------------------------
    def __len__(self) -> int:
        return int(self.t.shape[0])

    @property
    def start(self) -> int:
        return int(self.t[0]) if len(self) else 0

    @property
    def end(self) -> int:
        """Exclusive end: the timestamp just after the last bucket."""
        return int(self.t[-1]) + self.step_s if len(self) else 0

    def validate(self) -> "Series":
        """Raise ``ValueError`` unless the series honours the contract; returns self."""
        if self.step_s <= 0:
            raise ValueError(f"{self.key.signal}: step_s must be positive, got {self.step_s}")
        if self.t.dtype != np.int64:
            raise ValueError(f"{self.key.signal}: t must be int64, got {self.t.dtype}")
        if self.v.dtype != np.float64:
            raise ValueError(f"{self.key.signal}: v must be float64, got {self.v.dtype}")
        if self.t.shape != self.v.shape:
            raise ValueError(f"{self.key.signal}: t and v differ in length")
        if self.volume is not None and self.volume.shape != self.t.shape:
            raise ValueError(f"{self.key.signal}: volume and t differ in length")
        if len(self) > 1 and not np.all(np.diff(self.t) == self.step_s):
            raise ValueError(f"{self.key.signal}: t is not a regular ascending grid of {self.step_s}s")
        if self.meta.kind not in KINDS:
            raise ValueError(f"{self.key.signal}: unknown kind {self.meta.kind!r}")
        if self.meta.direction not in DIRECTIONS:
            raise ValueError(f"{self.key.signal}: unknown direction {self.meta.direction!r}")
        return self

    def copy(self, **changes) -> "Series":
        d = dict(key=self.key, meta=self.meta, step_s=self.step_s, t=self.t.copy(),
                 v=self.v.copy(), volume=None if self.volume is None else self.volume.copy())
        d.update(changes)
        return Series(**d)


def make_series(key: SeriesKey, meta: SignalMeta, step_s: int, t, v, volume=None) -> Series:
    """Build a series, coercing arrays to the contract dtypes, and validate it."""
    vol = None if volume is None else np.asarray(volume, dtype=np.float64)
    return Series(key=key, meta=meta, step_s=int(step_s), t=np.asarray(t, dtype=np.int64),
                  v=np.asarray(v, dtype=np.float64), volume=vol).validate()


# ---------------------------------------------------------------------------------------------
# Parquet through bytes
# ---------------------------------------------------------------------------------------------

class ByteStore(Protocol):
    """The slice of the Vigil store this module needs: whole objects in and out as bytes."""

    def put_bytes(self, path: str, data: bytes) -> None: ...

    def get_bytes(self, path: str) -> bytes: ...


def to_parquet_bytes(series: Sequence[Series]) -> bytes:
    """Encode series as one Parquet file (zstd) and return its bytes.

    Rows of all series are stacked; the metadata records each series' row range, so a reader
    never has to guess where one ends. Order is preserved exactly.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    entries = []
    offset = 0
    for s in series:
        s.validate()
        entries.append({"key": s.key.to_dict(), "meta": s.meta.to_dict(), "step_s": s.step_s,
                        "offset": offset, "length": len(s), "has_volume": s.volume is not None})
        offset += len(s)
    meta = {"version": PARQUET_FORMAT_VERSION, "series": entries}
    schema = pa.schema([("ts", pa.int64()), ("value", pa.float64()), ("volume", pa.float64())],
                       metadata={PARQUET_META_KEY: json.dumps(meta, sort_keys=True)})
    buf = io.BytesIO()
    # Regional shards can contain hundreds of millions of mostly empty historical buckets.
    # Keep the logical schema and row order, write bounded batches, and delta-encode regular timestamps.
    limit = 131072
    batches = []
    buffered = 0
    with pq.ParquetWriter(buf, schema, compression="zstd", use_dictionary=["value", "volume"],
                          column_encoding={"ts": "DELTA_BINARY_PACKED"}) as writer:
        for s in series:
            pos = 0
            while pos < len(s):
                stop = min(len(s), pos + limit - buffered)
                part = slice(pos, stop)
                volume = pa.nulls(stop - pos, type=pa.float64()) if s.volume is None else pa.array(
                    s.volume[part], type=pa.float64(), mask=np.isnan(s.volume[part]))
                batches.append(pa.record_batch([pa.array(s.t[part]), pa.array(s.v[part]), volume], schema=schema))
                buffered += stop - pos
                pos = stop
                if buffered == limit:
                    writer.write_table(pa.Table.from_batches(batches, schema=schema))
                    batches.clear()
                    buffered = 0
        if batches:
            writer.write_table(pa.Table.from_batches(batches, schema=schema))
    return buf.getvalue()


def from_parquet_bytes(data: bytes) -> list[Series]:
    """Decode bytes written by :func:`to_parquet_bytes` back into series."""
    import pyarrow.parquet as pq

    table = pq.read_table(io.BytesIO(data))
    md = table.schema.metadata or {}
    if PARQUET_META_KEY not in md:
        raise ValueError("not a Vigil series file: no vigil.series metadata")
    meta = json.loads(md[PARQUET_META_KEY])
    if meta.get("version") != PARQUET_FORMAT_VERSION:
        raise ValueError(f"unsupported Vigil series file version {meta.get('version')!r}")
    t_all = table.column("ts").to_numpy().astype(np.int64)
    v_all = table.column("value").to_numpy(zero_copy_only=False).astype(np.float64)
    vol_all = table.column("volume").to_numpy(zero_copy_only=False).astype(np.float64)
    out = []
    for e in meta["series"]:
        a, n = int(e["offset"]), int(e["length"])
        out.append(make_series(SeriesKey.from_dict(e["key"]), SignalMeta.from_dict(e["meta"]),
                               int(e["step_s"]), t_all[a:a + n], v_all[a:a + n],
                               vol_all[a:a + n] if e.get("has_volume") else None))
    return out


def write_parquet(path: str, series: Sequence[Series], *, store: ByteStore) -> None:
    """Write series to ``path`` inside the Vigil store (never straight to the filesystem)."""
    store.put_bytes(path, to_parquet_bytes(series))


def read_parquet(path: str, *, store: ByteStore) -> list[Series]:
    """Read series from ``path`` inside the Vigil store."""
    return from_parquet_bytes(store.get_bytes(path))


# ---------------------------------------------------------------------------------------------
# Grid helpers
# ---------------------------------------------------------------------------------------------

_AGGS = ("mean", "sum", "max", "min", "last")


def regularise(t, v, step_s: int, *, start: Optional[int] = None, end: Optional[int] = None,
               agg: str = "mean", volume=None):
    """Put irregular samples onto a regular grid of ``step_s`` seconds.

    Each sample falls into the bucket ``floor((t - start) / step_s)``; buckets with several
    samples are combined with ``agg`` (mean, sum, max, min or last); buckets with none are NaN.
    ``start`` defaults to the first sample rounded down to a multiple of the step (so grids from
    different sources line up), ``end`` (exclusive) to just after the last sample.
    Returns ``(t_grid, v_grid, volume_grid_or_None)``; volume is always summed.
    """
    if agg not in _AGGS:
        raise ValueError(f"agg must be one of {_AGGS}, got {agg!r}")
    t = np.asarray(t, dtype=np.int64)
    v = np.asarray(v, dtype=np.float64)
    ok = ~np.isnan(v)
    if start is None:
        start = int(t.min() // step_s * step_s) if t.size else 0
    if end is None:
        end = int((t.max() // step_s + 1) * step_s) if t.size else start
    n = max(0, (end - start + step_s - 1) // step_s)
    grid = start + step_s * np.arange(n, dtype=np.int64)
    idx = (t - start) // step_s
    keep = ok & (idx >= 0) & (idx < n)
    idx_k, v_k = idx[keep], v[keep]
    out = np.full(n, np.nan)
    if n and idx_k.size:
        cnt = np.bincount(idx_k, minlength=n)
        has = cnt > 0
        if agg in ("mean", "sum"):
            tot = np.bincount(idx_k, weights=v_k, minlength=n)
            out[has] = tot[has] / cnt[has] if agg == "mean" else tot[has]
        elif agg == "max":
            tmp = np.full(n, -np.inf)
            np.maximum.at(tmp, idx_k, v_k)
            out[has] = tmp[has]
        elif agg == "min":
            tmp = np.full(n, np.inf)
            np.minimum.at(tmp, idx_k, v_k)
            out[has] = tmp[has]
        else:  # last: samples sorted by time, so the last write wins
            order = np.argsort(t[keep], kind="stable")
            out[idx_k[order]] = v_k[order]
    vol_out = None
    if volume is not None:
        vol = np.asarray(volume, dtype=np.float64)
        vk = keep & ~np.isnan(vol)
        vol_out = np.full(n, np.nan)
        if n and vk.any():
            c = np.bincount(idx[vk], minlength=n)
            s = np.bincount(idx[vk], weights=vol[vk], minlength=n)
            vol_out[c > 0] = s[c > 0]
    return grid, out, vol_out


@dataclass
class CounterRate:
    """Result of :func:`counter_to_rate`: the per-second rate and where the counter reset."""
    rate: np.ndarray
    resets: int
    reset_ts: list[int] = field(default_factory=list)


def counter_to_rate(t, v) -> CounterRate:
    """Turn a monotonic counter into a per-second rate, handling resets the Prometheus way.

    Between two consecutive present samples the increase is ``v[i] - v[i-1]``. When the counter
    went down (a process restart reset it to zero), the increase is taken as ``v[i]`` itself:
    the counter restarted from zero and counted up to ``v[i]``. The rate at sample ``i`` is that
    increase over the time since the previous present sample; the first sample and samples
    after a missing one are NaN only when there is no earlier present sample at all.
    """
    t = np.asarray(t, dtype=np.int64)
    v = np.asarray(v, dtype=np.float64)
    rate = np.full(v.shape, np.nan)
    present = np.flatnonzero(~np.isnan(v))
    if present.size < 2:
        return CounterRate(rate=rate, resets=0)
    pv, pt = v[present], t[present]
    inc = np.diff(pv)
    reset = inc < 0
    inc = np.where(reset, pv[1:], inc)
    dt = np.diff(pt).astype(np.float64)
    rate[present[1:]] = inc / dt
    reset_ts = [int(x) for x in pt[1:][reset]]
    return CounterRate(rate=rate, resets=len(reset_ts), reset_ts=reset_ts)


def resample(series: Series, step_s: int, how: str = "mean") -> Series:
    """Coarsen a series to ``step_s`` (a whole multiple of its step), aligned to epoch multiples.

    ``how`` combines the values in each coarse bucket (mean, sum, max, min, last); NaNs are
    ignored and a coarse bucket with no present value stays NaN. Volume is summed.
    """
    if step_s == series.step_s:
        return series.copy()
    if step_s % series.step_s:
        raise ValueError(f"resample: {step_s}s is not a multiple of {series.step_s}s")
    start = series.start // step_s * step_s
    end = -(-series.end // step_s) * step_s
    t, v, vol = regularise(series.t, series.v, step_s, start=start, end=end, agg=how,
                           volume=series.volume)
    return Series(key=series.key, meta=series.meta, step_s=step_s, t=t, v=v, volume=vol)


def reindex(series: Series, start: int, end: int) -> Series:
    """Place a series on the grid ``[start, end)`` at its own step, NaN outside its data."""
    n = max(0, (end - start) // series.step_s)
    t = start + series.step_s * np.arange(n, dtype=np.int64)
    v = np.full(n, np.nan)
    vol = None if series.volume is None else np.full(n, np.nan)
    if len(series):
        idx = (series.t - start) // series.step_s
        ok = (idx >= 0) & (idx < n) & ((series.t - start) % series.step_s == 0)
        v[idx[ok]] = series.v[ok]
        if vol is not None:
            vol[idx[ok]] = series.volume[ok]
    return Series(key=series.key, meta=series.meta, step_s=series.step_s, t=t, v=v, volume=vol)


def join_history(baseline: Optional[Series], current: Series) -> tuple[Series, int]:
    """Join baseline weeks and the report period into one grid.

    Returns ``(joined, n_history)`` where the first ``n_history`` points are history (before the
    report starts) and the rest is the report period. Baseline points at or after the report
    start are ignored; a hole between the two is NaN.
    """
    if baseline is None or len(baseline) == 0:
        return current.copy(), 0
    if baseline.step_s != current.step_s:
        baseline = resample(baseline, current.step_s) if current.step_s % baseline.step_s == 0 \
            else baseline
        if baseline.step_s != current.step_s:
            raise ValueError("baseline step does not match the report step")
    start = baseline.start - (baseline.start - current.start) % current.step_s
    hist = reindex(baseline, start, current.start)
    n_hist = len(hist)
    v = np.concatenate([hist.v, current.v])
    t = np.concatenate([hist.t, current.t])
    vol = None
    if current.volume is not None or baseline.volume is not None:
        hv = hist.volume if hist.volume is not None else np.full(n_hist, np.nan)
        cv = current.volume if current.volume is not None else np.full(len(current), np.nan)
        vol = np.concatenate([hv, cv])
    return Series(key=current.key, meta=current.meta, step_s=current.step_s, t=t, v=v,
                  volume=vol), n_hist


#: The unit an import gives a panel with no unit whose title or query says it is a share
#: ("%", "ratio"): whether it runs 0-1 or 0-100 is decided from the values (resolve_units).
SHARE_UNIT = "share"


def resolve_units(series: Sequence[Series], baseline: Optional[Sequence[Series]] = None
                  ) -> tuple[list[Series], Optional[list[Series]]]:
    """Settle units that only the values can decide, the same way for every consumer:

    - a ``share`` series is ``percentunit`` when its values (report and baseline) stay in 0-1,
      ``percent`` when they stay in 0-100, and unitless otherwise;
    - on such a share whose values stay in 0-1 (only then: a title or query said "%" or
      "ratio"), Sev lines of which one is above 1 (and none above 100) were written as
      percentages ("Sev2 > 5%, Sev3 > 1%"): they become 0.05 and 0.01. A series with no unit
      and no such hint keeps its lines as written.

    Returns new lists; series that need nothing are passed through."""
    from dataclasses import replace

    base = {s.key: s for s in baseline or () if s is not None}
    out_s: list[Series] = []
    metas: dict[SeriesKey, SignalMeta] = {}
    for s in series:
        m = s.meta
        unit = (m.unit or "").strip()
        if unit != SHARE_UNIT:
            out_s.append(s)
            continue
        vals = [s.v[np.isfinite(s.v)]]
        b = base.get(s.key)
        if b is not None:
            vals.append(b.v[np.isfinite(b.v)])
        v = np.concatenate(vals) if vals else np.array([])
        lo = float(v.min()) if v.size else 0.0
        hi = float(v.max()) if v.size else 0.0
        changes: dict = {}
        if unit == SHARE_UNIT:
            changes["unit"] = ("percentunit" if lo >= 0 and hi <= 1.0 else
                               "percent" if lo >= 0 and hi <= 100.0 else None)
            unit = changes["unit"] or ""
        if changes.get("unit") == "percentunit":
            lines = {k: getattr(m, k) for k in ("sev2", "sev3") if getattr(m, k) is not None}
            if lines and 1.0 < max(lines.values()) <= 100.0:
                # one line past 1 on a 0-1 series: the lines were written as percentages
                changes.update({k: v / 100.0 for k, v in lines.items()})
        if changes:
            metas[s.key] = replace(m, **changes)
            s = s.copy(meta=metas[s.key])
        out_s.append(s)
    if baseline is None:
        return out_s, None
    return out_s, [b.copy(meta=metas[b.key]) if b is not None and b.key in metas else b
                   for b in baseline]


#: The suffix that makes a signal id unique when two signal sets use the same id for different
#: queries: ``errors__2``. Ids become label values (push-down) and file names, so the suffix is
#: label-safe; the old ``errors~2`` form is read as the new one wherever ids are compared.
DUP_SUFFIX = "__"


def canonical_signal_id(sig_id: str) -> str:
    """``errors~2`` (ids stored before the suffix became label-safe) -> ``errors__2``."""
    import re

    return re.sub(r"~(\d+)$", lambda m: f"{DUP_SUFFIX}{m.group(1)}", str(sig_id or ""))
