from __future__ import annotations
from dataclasses import dataclass, field
from typing import Literal, Optional
import numpy as np

Kind = Literal["availability", "latency", "errors", "traffic", "saturation", "queue", "business", "other"]
Direction = Literal["up_bad", "down_bad", "both"]
Plane = Literal["control", "data"]

@dataclass(frozen=True)
class SeriesKey:
    signal: str                      # signal id from the task's signal set
    region: Optional[str] = None
    service: Optional[str] = None
    labels: tuple[tuple[str, str], ...] = ()   # sorted, extra identifying labels

@dataclass(frozen=True)
class SignalMeta:
    kind: Kind = "other"
    direction: Direction = "both"
    unit: Optional[str] = None
    counter: bool = False            # monotonic counter (rate applied at collect)
    plane: Optional[Plane] = None
    quantile: Optional[float] = None # 0.95 / 0.99 for latency
    min_volume: Optional[float] = None  # e.g. min requests per bucket for latency

@dataclass
class Series:
    key: SeriesKey
    meta: SignalMeta
    step_s: int
    t: np.ndarray      # int64 epoch seconds, ascending, regular grid
    v: np.ndarray      # float64, NaN = missing
    volume: Optional[np.ndarray] = None  # request counts per bucket when known
