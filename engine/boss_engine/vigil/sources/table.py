"""Tables as a Vigil metric source: an uploaded CSV or Parquet file (bytes in), or a SQL query.

A :class:`ColumnMapping` says which column is the timestamp, which is the value, which columns
are dimensions (``{"region": "dc", "service": "app"}``), and optionally which column names the
signal (a long table with many metrics) and which holds a volume (request count per row).

Rows are bucketed onto the run's grid (``agg``: mean, sum, max, min or last per bucket).

SQL: BOSS has no read-only connector to a customer warehouse today, so :class:`SqlTableSource`
takes a SQLAlchemy engine the CALLER built (with whatever credential handling that caller
owns): Postgres only, never BOSS's own database, in its own transaction under ``SET TRANSACTION
READ ONLY`` and a statement timeout, bound parameters, streamed with a row cap; the same
discipline as the ``query_project_data`` tool. It never holds a credential itself.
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
    SourceTimeout,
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


def aggregate_rows(rows: Iterable[Mapping[str, Any]], m: ColumnMapping, sq: SignalQuery,
                   start: int, end: int, step_s: int, dims: Dims = None) -> list[Series]:
    """Rows -> Series on the grid, in one pass with running per-cell accumulators (no row is
    kept, so a streamed SQL result is never materialised)."""
    want = (sq.query or "").strip()
    t = grid(start, end, step_s)
    if not len(t):
        return []
    n = len(t)
    groups: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        if m.signal and want not in ("", "*") and str(row.get(m.signal)) != want:
            continue
        ts = parse_ts(row.get(m.timestamp), m.timestamp_unit)
        if not math.isfinite(ts) or ts < t[0] or ts >= t[-1] + step_s:
            continue
        labels = {d: str(row.get(c, "") or "") for d, c in m.dimensions.items()}
        if not matches_dims(labels, dims):
            continue
        try:
            val = float(row.get(m.value))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        key = tuple(sorted(labels.items()))
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"labels": labels, "sum": np.zeros(n), "cnt": np.zeros(n),
                               "min": np.full(n, np.inf), "max": np.full(n, -np.inf),
                               "last_t": np.full(n, -np.inf), "last": np.full(n, np.nan),
                               "vol": np.zeros(n), "has_vol": np.zeros(n, dtype=bool)}
        i = int((ts - t[0]) // step_s)
        g["sum"][i] += val
        g["cnt"][i] += 1
        g["min"][i] = min(g["min"][i], val)
        g["max"][i] = max(g["max"][i], val)
        if ts >= g["last_t"][i]:
            g["last_t"][i], g["last"][i] = ts, val
        if m.volume:
            try:
                g["vol"][i] += float(row.get(m.volume) or 0)
                g["has_vol"][i] = True
            except (TypeError, ValueError):
                pass
    out = []
    for g in groups.values():
        has = g["cnt"] > 0
        v = np.full(n, np.nan)
        if m.agg == "mean":
            v[has] = g["sum"][has] / g["cnt"][has]
        elif m.agg == "sum":
            v[has] = g["sum"][has]
        elif m.agg == "max":
            v[has] = g["max"][has]
        elif m.agg == "min":
            v[has] = g["min"][has]
        else:
            v[has] = g["last"][has]
        vol = None
        if m.volume:
            vol = np.where(g["has_vol"], g["vol"], np.nan)
        out.append(Series(key=series_key(sq, g["labels"]), meta=sq.meta, step_s=int(step_s),
                          t=t.copy(), v=v, volume=vol))
    return sorted(out, key=lambda s: (s.key.region or "", s.key.service or "", s.key.labels))


def label_values_of(rows: Iterable[Mapping[str, Any]], m: ColumnMapping, label: str,
                    match: Optional[str] = None) -> list[str]:
    col = m.dimensions.get(label, label)
    out = set()
    for row in rows:
        if match and m.signal and str(row.get(m.signal)) != match:
            continue
        v = row.get(col)
        if v not in (None, ""):
            out.add(str(v))
    return sorted(out)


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

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]:
        """``signal_query.query`` names the signal value to select when the mapping has a
        signal column (empty or ``*`` = all rows)."""
        sq = as_signal_query(signal_query, meta=self.meta)
        return aggregate_rows(self._rows, self.mapping, sq, start, end, step_s, dims)

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]:
        """``label`` is a dimension name (or a raw column name); ``match`` a signal value."""
        return label_values_of(self._rows, self.mapping, label, match)

    def signals(self) -> list[str]:
        if not self.mapping.signal:
            return []
        return sorted({str(r.get(self.mapping.signal)) for r in self._rows
                       if r.get(self.mapping.signal) not in (None, "")})


class SqlTableSource:
    """A SQL query over a caller-supplied engine: Postgres only, read-only, bound parameters,
    a statement timeout, streamed and capped.

    ``sql`` must be one SELECT and may use ``:start`` / ``:end`` (epoch seconds) and
    ``:signal`` binds; the result is mapped like a table upload. BOSS's own database is refused
    (a metric source never reads BOSS's tables). Other dialects are refused until a read-only
    mode is enforced for them."""

    kind = "sql"
    TIMEOUT_S = 120

    def __init__(self, engine: Any, sql: str, mapping: ColumnMapping, *,
                 params: Optional[dict[str, Any]] = None, name: str = "sql",
                 meta: Optional[SignalMeta] = None, row_cap: int = 2_000_000,
                 settings: Any = None):
        text = (sql or "").strip().rstrip(";")
        if not text.lower().startswith(("select", "with")) or ";" in text:
            raise SourceBadQuery("a SQL source runs exactly one SELECT", source=name)
        dialect = getattr(getattr(engine, "dialect", None), "name", "")
        if dialect != "postgresql":
            raise SourceBadQuery(f"{name}: only Postgres sources are read for now (read-only is "
                                 f"enforced there); this engine is {dialect or 'unknown'}",
                                 source=name)
        # An early, cheap refusal by URL; the authoritative check runs on the connection.
        if is_boss_database(engine, settings):
            raise SourceBadQuery(f"{name}: BOSS's own database is never a metric source",
                                 source=name)
        self.engine, self.sql, self.mapping = engine, text, mapping
        self.params, self.name, self.meta, self.row_cap = dict(params or {}), name, meta, row_cap
        self.settings = settings


    def _stream(self, start: int, end: int, signal: str, consume):
        """Run the query read-only with a statement timeout and feed the rows to ``consume``
        as a stream (server-side cursor); refuses past ``row_cap`` rows."""
        from sqlalchemy import text as sql_text

        binds = {**self.params}
        if ":start" in self.sql:
            binds["start"] = int(start)
        if ":end" in self.sql:
            binds["end"] = int(end)
        if ":signal" in self.sql:
            binds["signal"] = signal
        cap, name = self.row_cap, self.name

        def capped(result):
            for i, row in enumerate(result):
                if i >= cap:
                    raise SourceBadQuery(f"{name}: more than {cap:,} rows; aggregate in SQL",
                                         source=name)
                yield row

        try:
            with self.engine.connect() as c, c.begin():
                c.execute(sql_text("SET TRANSACTION READ ONLY"))
                c.execute(sql_text(f"SET LOCAL statement_timeout = '{int(self.TIMEOUT_S)}s'"))
                # Connected: is this BOSS's own database under another name (localhost,
                # 127.0.0.1, a socket, a DNS alias)? Judged on the server, not the URL.
                if is_boss_fingerprint(server_fingerprint(c), self.settings):
                    raise SourceBadQuery(f"{self.name}: BOSS's own database is never a metric "
                                         "source", source=self.name)
                res = c.execution_options(stream_results=True, max_row_buffer=5000).execute(
                    sql_text(self.sql), binds)
                return consume(capped(res.mappings()))
        except SourceBadQuery:
            raise
        except Exception as exc:  # noqa: BLE001 — the database's words, as a bad query
            first = str(exc).splitlines()[0][:300]
            if "statement timeout" in first or "canceling statement" in first:
                raise SourceTimeout(f"{self.name}: the query ran past {self.TIMEOUT_S}s",
                                    source=self.name) from None
            raise SourceBadQuery(f"{self.name}: {first}", source=self.name) from None

    def capabilities(self) -> Capabilities:
        return Capabilities(promql_pushdown=False, promql=False, max_step_s=86400 * 7,
                            min_step_s=1, max_points_per_query=self.row_cap,
                            rate_limit_per_s=2.0, timeout_s=float(self.TIMEOUT_S),
                            scrape_interval_s=0)

    def query_range(self, signal_query: Union[SignalQuery, str], start: int, end: int,
                    step_s: int, dims: Dims = None) -> list[Series]:
        sq = as_signal_query(signal_query, meta=self.meta)
        return self._stream(start, end, sq.query, lambda rows: aggregate_rows(
            rows, self.mapping, sq, start, end, step_s, dims))

    def label_values(self, label: str, match: Optional[str] = None) -> list[str]:
        return self._stream(0, 2**31, match or "",
                            lambda rows: label_values_of(rows, self.mapping, label, match))


def server_fingerprint(connection: Any) -> tuple:
    """Which Postgres database a connection reached, judged by the server: the postmaster's
    start time (unique per server instance, to the microsecond) and the database name. Any
    alias of BOSS's own database (localhost, 127.0.0.1, a unix socket, a DNS name in any
    case) gives the same fingerprint."""
    from sqlalchemy import text as sql_text

    started, db = connection.execute(sql_text(
        "SELECT pg_postmaster_start_time(), current_database()")).one()
    return (started.isoformat() if hasattr(started, "isoformat") else str(started), str(db))


_BOSS_FINGERPRINTS: dict[str, tuple] = {}


def boss_fingerprint(settings: Any = None, *, fresh: bool = False) -> tuple:
    """BOSS's own database's fingerprint, read from BOSS's own engine and cached per process
    (``fresh`` re-reads it: a restart of BOSS's Postgres changes the start time)."""
    if settings is None:
        from ...config import get_settings

        settings = get_settings()
    url = str(getattr(settings, "database_url", "") or "")
    got = None if fresh else _BOSS_FINGERPRINTS.get(url)
    if got is None:
        from ...db import get_engine

        with get_engine(settings).connect() as c:
            got = server_fingerprint(c)
        _BOSS_FINGERPRINTS[url] = got
    return got


def is_boss_fingerprint(target: tuple, settings: Any = None) -> bool:
    """Is ``target`` BOSS's own database? A mismatch with the cached fingerprint is confirmed
    against BOSS's live one before the query may run, so a restart of BOSS's Postgres (a new
    start time) never lets an alias through on a stale cache."""
    if target == boss_fingerprint(settings):
        return True
    return target == boss_fingerprint(settings, fresh=True)


def _db_identity(url: Any) -> tuple[str, int, str]:
    from sqlalchemy.engine import make_url

    u = make_url(str(url)) if not hasattr(url, "host") else url
    return ((u.host or "localhost").lower(), int(u.port or 5432), (u.database or "").lower())


def is_boss_database(engine: Any, settings: Any = None) -> bool:
    """Is ``engine`` pointed at BOSS's own database (same host, port and database name)?"""
    if settings is None:
        from ...config import get_settings

        settings = get_settings()
    own = str(getattr(settings, "database_url", "") or "")
    if not own:
        return False
    try:
        return _db_identity(engine.url) == _db_identity(own)
    except Exception:  # noqa: BLE001 — an unreadable URL is not proof of a different database
        return True
