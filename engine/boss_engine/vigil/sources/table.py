"""Tables as a Vigil metric source: an uploaded CSV or Parquet file (bytes in), or a SQL query.

A :class:`ColumnMapping` says which column is the timestamp, which is the value, which columns
are dimensions (``{"region": "dc", "service": "app"}``), and optionally which column names the
signal (a long table with many metrics) and which holds a volume (request count per row).

Rows are bucketed onto the run's grid (``agg``: mean, sum, max, min or last per bucket).

SQL: BOSS has no read-only connector to a customer warehouse today, so :class:`SqlTableSource`
takes a SQLAlchemy engine the CALLER built (with whatever credential handling that caller
owns) and runs the query in its own transaction under ``SET TRANSACTION READ ONLY`` (Postgres)
with bound parameters, the same discipline as the ``query_project_data`` tool. It never holds a
credential itself.
"""
from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence, Union

import numpy as np

from ..series import Series, SignalMeta
from .base import (
    Capabilities,
    Dims,
    SignalQuery,
    SourceBadQuery,
    as_signal_query,
    grid,
    matches_dims,
    series_key,
)

AGGS = ("mean", "sum", "max", "min", "last")


@dataclass
class ColumnMapping:
    timestamp: str = "timestamp"
    value: str = "value"
    dimensions: dict[str, str] = field(default_factory=dict)   # dim name -> column
    signal: Optional[str] = None      # column naming the signal in a long table
    volume: Optional[str] = None
    timestamp_unit: str = "auto"      # auto | s | ms | us | ns | iso
    agg: str = "mean"

    def __post_init__(self) -> None:
        if self.agg not in AGGS:
            raise SourceBadQuery(f"agg must be one of {AGGS}, not {self.agg!r}")


def parse_ts(raw: Any, unit: str = "auto") -> float:
    """A timestamp cell -> epoch seconds (NaN when unreadable)."""
    if raw is None or raw == "":
        return math.nan
    if isinstance(raw, datetime):
        return (raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)).timestamp()
    if hasattr(raw, "timestamp") and not isinstance(raw, (int, float, str)):
        return float(raw.timestamp())
    if unit != "iso":
        try:
            x = float(raw)
        except (TypeError, ValueError):
            x = None
        if x is not None:
            if unit == "auto":
                unit = "ns" if x > 1e17 else "us" if x > 1e14 else "ms" if x > 1e11 else "s"
            return x / {"s": 1, "ms": 1e3, "us": 1e6, "ns": 1e9}[unit]
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return math.nan
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


class TableSource:
    """Rows already in memory (from an upload or a SQL result)."""

    kind = "table"

    def __init__(self, rows: Sequence[Mapping[str, Any]], mapping: ColumnMapping, *,
                 name: str = "table", meta: Optional[SignalMeta] = None):
        self.mapping = mapping
        self.name = name
        self.meta = meta or SignalMeta()
        self._rows = list(rows)
        if self._rows:
            cols = set(self._rows[0].keys())
            need = {mapping.timestamp, mapping.value, *mapping.dimensions.values()}
            if mapping.signal:
                need.add(mapping.signal)
            if mapping.volume:
                need.add(mapping.volume)
            missing = sorted(c for c in need if c not in cols)
            if missing:
                raise SourceBadQuery(f"{name}: columns not in the table: {', '.join(missing)} "
                                     f"(has {', '.join(sorted(map(str, cols)))})", source=name)

    # -- constructors --------------------------------------------------------
    @classmethod
    def from_csv(cls, data: bytes, mapping: ColumnMapping, **kw: Any) -> "TableSource":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise SourceBadQuery("the CSV is not UTF-8") from None
        reader = csv.DictReader(io.StringIO(text))
        return cls(list(reader), mapping, **kw)

    @classmethod
    def from_parquet(cls, data: bytes, mapping: ColumnMapping, **kw: Any) -> "TableSource":
        try:
            import pyarrow.parquet as pq
        except ImportError:  # pragma: no cover - pyarrow is an engine dependency
            raise SourceBadQuery("Parquet needs pyarrow") from None
        try:
            table = pq.read_table(io.BytesIO(data))
        except Exception as exc:  # noqa: BLE001 — any unreadable file is a bad upload
            raise SourceBadQuery(f"not a readable Parquet file: {exc}") from None
        return cls(table.to_pylist(), mapping, **kw)

    @classmethod
    def from_upload(cls, data: bytes, filename: str, mapping: ColumnMapping, **kw: Any) -> "TableSource":
        if filename.lower().endswith((".parquet", ".pq")) or data[:4] == b"PAR1":
            return cls.from_parquet(data, mapping, **kw)
        return cls.from_csv(data, mapping, **kw)

    # -- protocol --------------------------------------------------------------
    def capabilities(self) -> Capabilities:
        return Capabilities(promql_pushdown=False, promql=False, max_step_s=86400 * 7,
                            min_step_s=1, max_points_per_query=10**9, rate_limit_per_s=1000.0,
                            timeout_s=60.0, scrape_interval_s=0, label_values=True)

    def _dim_labels(self, row: Mapping[str, Any]) -> dict[str, str]:
        return {d: str(row.get(c, "") or "") for d, c in self.mapping.dimensions.items()}

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]:
        """``signal_query.query`` names the signal value to select when the mapping has a
        signal column (empty or ``*`` = all rows)."""
        sq = as_signal_query(signal_query, meta=self.meta)
        m = self.mapping
        want = (sq.query or "").strip()
        t = grid(start, end, step_s)
        groups: dict[tuple, dict[str, Any]] = {}
        for row in self._rows:
            if m.signal and want not in ("", "*") and str(row.get(m.signal)) != want:
                continue
            ts = parse_ts(row.get(m.timestamp), m.timestamp_unit)
            if not math.isfinite(ts) or not len(t) or ts < t[0] or ts >= t[-1] + step_s:
                continue
            labels = self._dim_labels(row)
            if not matches_dims(labels, dims):
                continue
            key = tuple(sorted(labels.items()))
            g = groups.setdefault(key, {"labels": labels, "cells": {}, "vol": {}})
            i = int((ts - t[0]) // step_s)
            try:
                val = float(row.get(m.value))
            except (TypeError, ValueError):
                continue
            g["cells"].setdefault(i, []).append((ts, val))
            if m.volume:
                try:
                    g["vol"][i] = g["vol"].get(i, 0.0) + float(row.get(m.volume) or 0)
                except (TypeError, ValueError):
                    pass
        out = []
        for g in groups.values():
            v = np.full(t.shape, np.nan)
            for i, cells in g["cells"].items():
                vals = [x for _ts, x in cells if math.isfinite(x)]
                if not vals:
                    continue
                if m.agg == "mean":
                    v[i] = sum(vals) / len(vals)
                elif m.agg == "sum":
                    v[i] = sum(vals)
                elif m.agg == "max":
                    v[i] = max(vals)
                elif m.agg == "min":
                    v[i] = min(vals)
                else:
                    v[i] = max(cells, key=lambda c: c[0])[1]
            vol = None
            if m.volume:
                vol = np.full(t.shape, np.nan)
                for i, x in g["vol"].items():
                    vol[i] = x
            out.append(Series(key=series_key(sq, g["labels"]), meta=sq.meta, step_s=int(step_s),
                              t=t.copy(), v=v, volume=vol))
        return sorted(out, key=lambda s: (s.key.region or "", s.key.service or "", s.key.labels))

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]:
        """``label`` is a dimension name (or a raw column name); ``match`` a signal value."""
        col = self.mapping.dimensions.get(label, label)
        out = set()
        for row in self._rows:
            if match and self.mapping.signal and str(row.get(self.mapping.signal)) != match:
                continue
            v = row.get(col)
            if v not in (None, ""):
                out.add(str(v))
        return sorted(out)

    def signals(self) -> list[str]:
        if not self.mapping.signal:
            return []
        return sorted({str(r.get(self.mapping.signal)) for r in self._rows
                       if r.get(self.mapping.signal) not in (None, "")})


class SqlTableSource:
    """A SQL query over a caller-supplied engine, read-only, bound parameters.

    ``sql`` must be one SELECT and may use ``:start`` / ``:end`` (epoch seconds) and
    ``:signal`` binds; the result is mapped like a table upload."""

    kind = "sql"

    def __init__(self, engine: Any, sql: str, mapping: ColumnMapping, *,
                 params: Optional[dict[str, Any]] = None, name: str = "sql",
                 meta: Optional[SignalMeta] = None, row_cap: int = 2_000_000):
        text = (sql or "").strip().rstrip(";")
        if not text.lower().startswith(("select", "with")) or ";" in text:
            raise SourceBadQuery("a SQL source runs exactly one SELECT", source=name)
        self.engine, self.sql, self.mapping = engine, text, mapping
        self.params, self.name, self.meta, self.row_cap = dict(params or {}), name, meta, row_cap

    def _rows(self, start: int, end: int, signal: str = "") -> list[dict[str, Any]]:
        from sqlalchemy import text as sql_text

        binds = {**self.params}
        if ":start" in self.sql:
            binds["start"] = int(start)
        if ":end" in self.sql:
            binds["end"] = int(end)
        if ":signal" in self.sql:
            binds["signal"] = signal
        try:
            with self.engine.connect() as c, c.begin():
                if c.dialect.name == "postgresql":
                    c.execute(sql_text("SET TRANSACTION READ ONLY"))
                res = c.execute(sql_text(self.sql), binds)
                rows = [dict(r) for r in res.mappings().fetchmany(self.row_cap + 1)]
        except SourceBadQuery:
            raise
        except Exception as exc:  # noqa: BLE001 — the database's words, as a bad query
            raise SourceBadQuery(f"{self.name}: {str(exc).splitlines()[0][:300]}",
                                 source=self.name) from None
        if len(rows) > self.row_cap:
            raise SourceBadQuery(f"{self.name}: more than {self.row_cap:,} rows; aggregate in SQL",
                                 source=self.name)
        return rows

    def capabilities(self) -> Capabilities:
        return Capabilities(promql_pushdown=False, promql=False, max_step_s=86400 * 7,
                            min_step_s=1, max_points_per_query=self.row_cap,
                            rate_limit_per_s=2.0, timeout_s=120.0, scrape_interval_s=0)

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]:
        sq = as_signal_query(signal_query, meta=self.meta)
        rows = self._rows(start, end, sq.query)
        return TableSource(rows, self.mapping, name=self.name, meta=self.meta).query_range(
            sq, start, end, step_s, dims)

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]:
        rows = self._rows(0, 2**31, match or "")
        return TableSource(rows, self.mapping, name=self.name).label_values(label, match)
