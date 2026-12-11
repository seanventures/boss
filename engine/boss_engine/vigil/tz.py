"""Local time for seasonal baselines.

Traffic follows people, and people follow their local clock. A service in New York is busy at
14:00 New York time all year, which is 19:00 UTC in winter and 18:00 UTC in summer. If "the
same time last week" were taken in UTC, every week after a daylight-saving change would
compare 14:00 with 13:00 (or 15:00) and raise false alarms on every series for weeks.

So every region carries a timezone (an IANA name such as ``America/New_York``; default UTC),
and hour-of-week slots, the same-time-of-day fallback, weekday/weekend classes and the weekly
pattern profile are all built in that local time. This module turns epoch seconds into UTC
offsets per point, cheaply: offsets only change on the hour, so they are looked up once per
hour of the range and cached.
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from typing import Optional

import numpy as np

UTC_NAMES = frozenset({"", "UTC", "Etc/UTC", "GMT", "Z", "utc"})


def check_timezone(name: Optional[str]) -> Optional[str]:
    """Return a problem description for an unknown timezone name, or None when it is valid."""
    if name is None or name in UTC_NAMES:
        return None
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)
    except Exception:  # ZoneInfoNotFoundError, ValueError for malformed keys
        return f"unknown timezone {name!r} (use an IANA name such as Europe/Paris)"
    return None


@lru_cache(maxsize=256)
def _hourly_offsets(name: str, h0: int, h1: int) -> np.ndarray:
    from zoneinfo import ZoneInfo

    zi = ZoneInfo(name)
    hours = np.arange(h0, h1 + 1, dtype=np.int64)
    out = np.empty(hours.shape, dtype=np.int64)
    for i, h in enumerate(hours.tolist()):
        out[i] = int(datetime.fromtimestamp(h * 3600, tz=timezone.utc).astimezone(zi)
                     .utcoffset().total_seconds())
    out.setflags(write=False)
    return out


def utc_offsets(name: Optional[str], t: np.ndarray) -> Optional[np.ndarray]:
    """UTC offset in seconds for each epoch second in ``t`` (None for UTC)."""
    if name is None or name in UTC_NAMES or t.size == 0:
        return None
    h = np.asarray(t, dtype=np.int64) // 3600
    h0, h1 = int(h.min()), int(h.max())
    off = _hourly_offsets(name, h0, h1)
    out = off[h - h0]
    return None if not np.any(out) else out.astype(np.int64)


def local_seconds(t: np.ndarray, off: Optional[np.ndarray]) -> np.ndarray:
    """Epoch seconds shifted into local wall-clock time."""
    t = np.asarray(t, dtype=np.int64)
    return t if off is None else t + off


def local_weekday(t: np.ndarray, off: Optional[np.ndarray]) -> np.ndarray:
    """Local day of week, Monday = 0 (1970-01-01 was a Thursday)."""
    return ((local_seconds(t, off) // 86400) + 3) % 7


def is_weekend(t: np.ndarray, off: Optional[np.ndarray]) -> np.ndarray:
    return local_weekday(t, off) >= 5
