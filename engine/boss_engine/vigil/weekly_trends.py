"""Like-for-like week comparisons independent of anomaly or incident thresholds."""
from collections import defaultdict

import numpy as np

WEEK = 7 * 86400


def compare(current, baseline, start, end):
    if end - start != WEEK:
        return []
    prior = {s.key: s for s in baseline}
    groups = defaultdict(list)
    excursions = defaultdict(set)
    daily = defaultdict(lambda: [[] for _ in range(7)])
    for s in current:
        b = prior.get(s.key)
        if b is None or s.meta.counter or s.step_s <= 0 or b.step_s != s.step_s:
            continue
        _, now, before = np.intersect1d(s.t - WEEK, b.t, return_indices=True)
        good = ((s.t[now] >= start) & (s.t[now] < end) &
                np.isfinite(s.v[now]) & np.isfinite(b.v[before]))
        coverage = good.sum() * s.step_s / WEEK
        if coverage < 0.8:
            continue
        indices = now[good]
        values = s.v[indices]
        prior_values = b.v[before[good]]
        peak = int(indices[np.argmax(values)])
        trough = int(indices[np.argmin(values)])
        group = s.key.signal, s.key.region, s.key.service, s.meta.unit
        days = (s.t[indices] - start) // 86400
        for day in np.unique(days):
            daily[group][int(day)].append(float(values[days == day].mean()))
        # Compare each series with its own prior range. Overlapping series count once per UTC slot.
        outside = (values > prior_values.max()) | (values < prior_values.min())
        excursions[group].update(map(int, s.t[indices[outside]]))
        groups[group].append((
            float(values.mean()), float(prior_values.mean()), min(1.0, coverage),
            (float(s.v[peak]), int(s.t[peak])), (float(s.v[trough]), int(s.t[trough])),
            float(prior_values.max()), float(prior_values.min())))
    rows = []
    for group, pairs in groups.items():
        signal, region, service, unit = group
        # Equal weighting of the same eligible series in both weeks avoids fleet churn.
        now, previous = map(float, np.mean([p[:2] for p in pairs], axis=0))
        scale = abs(now) + abs(previous)
        if scale and now != previous:
            peak, peak_at = max(p[3] for p in pairs)
            trough, trough_at = min(p[4] for p in pairs)
            times = excursions[group]
            shape = {"excursion_slots": 0, "excursion_days": 0}
            if times:
                first, last = min(times), max(times)
                shape = {"excursion_first": first, "excursion_last": last,
                         "excursion_slots": len(times),
                         "excursion_days": len({(ts - start) // 86400 for ts in times})}
            rows.append({"daily_means": [float(np.mean(v)) if v else None for v in daily[group]],
                         **shape, "signal": signal, "region": region, "service": service, "unit": unit,
                         "current": now, "previous": previous, "series": len(pairs),
                         "highest_series_sample": peak, "peak_ts": peak_at,
                         "lowest_series_sample": trough, "trough_ts": trough_at,
                         "previous_series_max": max(p[5] for p in pairs),
                         "previous_series_min": min(p[6] for p in pairs),
                         "coverage": float(min(p[2] for p in pairs)),
                         "change_pct": 100 * (now - previous) / abs(previous) if previous else None,
                         "rank": abs(now - previous) / scale})
    return sorted(rows, key=lambda r: (-r["rank"], r["signal"], r["service"] or ""))
