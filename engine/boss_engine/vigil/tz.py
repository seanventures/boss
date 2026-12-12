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


# ---------------------------------------------------------------------------------------------
# A missing timezone, spotted from the data
# ---------------------------------------------------------------------------------------------

# Named zones are tried beside whole-hour fixed offsets because only a zone with daylight saving
# can explain a weekly pattern that moves by an hour twice a year.
SUSPECT_ZONES = ("America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
                 "America/Sao_Paulo", "Europe/London", "Europe/Berlin", "Australia/Sydney",
                 "Asia/Kolkata", "Asia/Dubai", "Asia/Singapore", "Asia/Tokyo")
SUSPECT_MIN_GAIN = 0.3


def _profile_sse(hours_t: np.ndarray, y: np.ndarray, off: Optional[np.ndarray]) -> float:
    """Squared error of a local-time model: one level per (hour of day, weekend or not)."""
    loc = local_seconds(hours_t, off)
    cell = ((loc % 86400) // 3600).astype(np.int64) + 24 * is_weekend(hours_t, off)
    cnt = np.bincount(cell, minlength=48).astype(np.float64)
    tot = np.bincount(cell, weights=y, minlength=48)
    mean = np.where(cnt > 0, tot / np.maximum(cnt, 1), 0.0)
    return float(np.sum((y - mean[cell]) ** 2))


def suggest_timezone(samples: list[tuple[np.ndarray, np.ndarray]]) -> Optional[dict]:
    """A better-fitting local clock for series currently read in UTC, or None.

    In plain words: if the busy hours and the weekend dip line up much better (by at least
    ``SUSPECT_MIN_GAIN`` of the unexplained variation) when the data is read in some other
    timezone, the region's timezone is probably not set. ``samples`` are ``(t, x)`` pairs of
    seasonal series from one region (history and report). Returns the best candidate as
    ``{"suggested_timezone", "suggested_offset_h", "gain"}``.
    """
    rows = []
    for t, x in samples:
        ok = ~np.isnan(x)
        if ok.sum() < 7 * 24 * 12:
            continue
        h = t[ok] // 3600
        hu, inv = np.unique(h, return_inverse=True)
        tot = np.bincount(inv, weights=x[ok])
        cnt = np.bincount(inv)
        y = tot / cnt
        med = float(np.median(np.abs(y)))
        if med <= 0:
            continue
        rows.append((hu * 3600, y / med))
    if not rows:
        return None
    cands: list[tuple[str, Optional[str], int]] = [("UTC", None, 0)]
    cands += [(f"UTC{o:+d}", None, o) for o in range(-12, 15) if o != 0]
    cands += [(z, z, 0) for z in SUSPECT_ZONES]
    scores = []
    for label, zone, fixed in cands:
        sse = 0.0
        for ht, y in rows:
            if zone is not None:
                off = utc_offsets(zone, ht)
                off = np.zeros_like(ht) if off is None else off
            else:
                off = np.full(ht.shape, fixed * 3600, dtype=np.int64)
            sse += _profile_sse(ht, y, off)
        scores.append((sse, len(scores), label, zone, fixed))
    base = scores[0][0]
    best = min(scores)
    if base <= 0 or best[2] == "UTC":
        return None
    gain = 1.0 - best[0] / base
    if gain < SUSPECT_MIN_GAIN:
        return None
    ht0 = rows[0][0]
    zone = best[3]
    if zone is None:
        # A fixed offset won: name a zone a person can set. A named zone that fits as well (no
        # daylight-saving change inside the data) is preferred; else the IANA fixed-offset zone
        # (Etc/GMT-8 is UTC+8: the Etc names have the sign inverted).
        named = sorted((sc for sc in scores if sc[3] is not None and sc[0] <= best[0] * 1.001),
                       key=lambda sc: (sc[0], sc[1]))
        if named:
            zone = named[0][3]
        elif int(best[4]) == best[4] and -12 <= int(best[4]) <= 14:
            zone = f"Etc/GMT{-int(best[4]):+d}"
    if best[3] is not None:
        off_now = utc_offsets(best[3], ht0[-1:])
        off_h = 0.0 if off_now is None else float(off_now[0]) / 3600
    else:
        off_h = float(best[4])
    return {"suggested_timezone": zone, "suggested_offset_h": off_h, "gain": round(gain, 3)}
