"""Review should-fixes on the enterprise contributor's second patch (v1.5.3)."""
from __future__ import annotations

from itertools import count

import numpy as np
import pytest

from boss_engine.vigil import pipeline
from boss_engine.vigil.sources.base import (Capabilities, RateLimiter, SignalQuery,
                                            SourceReconnectRequired)
from boss_engine.vigil.sources.governed_mcp import GovernedSource
from boss_engine.vigil.sources.mcp import McpMetricSource


class EndlessProfile:
    """A profile whose requests never end (a discovery answer that keeps asking for more)."""

    def requests(self, sq, start, end, step, dims):
        for i in count():
            yield {"n": i}

    def series(self, output, args):
        return {"series": [{"labels": {}, "points": [[0, 1.0]]}]}


def _source(profile, read):
    src = GovernedSource.__new__(GovernedSource)
    McpMetricSource.__init__(src, None, None, "ops", {"id": "g"}, "q", tenant_scope=("", "ops"))
    src.profile, src.dashboard_tool, src.workflow_run = profile, "d", None
    src._limiter = RateLimiter(1e6)
    src._read = read
    return src


def test_a_profile_that_never_stops_asking_is_capped_and_says_so():
    reads = []
    src = _source(EndlessProfile(), lambda tool, args: reads.append(args) or {})
    got = src.query_range(SignalQuery(id="s", query="up"), 0, 3600, 300)
    assert len(reads) == GovernedSource.MAX_READS_PER_SIGNAL and isinstance(got, list)
    assert src.capped == {"s": "request cap reached"}
    # The next signal starts with its own budget.
    reads.clear()
    src.query_range(SignalQuery(id="t", query="up"), 0, 3600, 300)
    assert len(reads) == GovernedSource.MAX_READS_PER_SIGNAL      # not a shared budget
    assert src.capped.get("t") == "request cap reached"


def test_windows_per_signal_are_capped_too():
    class Windows(EndlessProfile):
        def requests(self, sq, start, end, step, dims):
            yield {"one": True}

        def query_windows(self, sq, start, end, step):
            for _ in count():
                yield start, end

    reads = []
    src = _source(Windows(), lambda tool, args: reads.append(args) or {})
    src.query_range(SignalQuery(id="s", query="up"), 0, 3600, 300)
    assert len(reads) == GovernedSource.MAX_WINDOWS_PER_SIGNAL
    assert src.capped == {"s": "request cap reached"}


SCOPE = {"period": {"start": 1_000_000, "end": 1_000_000 + 86400}, "step_s": 300,
         "baseline_weeks": 1, "region_label": "region",
         "signals": [{"id": f"sig{i}", "title": f"S{i}", "datasource": {}, "query": f"up{i}"}
                     for i in range(4)]}


def test_signals_after_a_reconnect_are_recorded_as_skipped():
    class Src:
        name = "mcp:Grafana"
        calls = 0

        def capabilities(self):
            return Capabilities()

        def query_range(self, sq, start, end, step, dims=None):
            Src.calls += 1
            if sq.id == "sig1":
                raise SourceReconnectRequired("sign in again")
            return []

    cov = pipeline.collect_region({"key": "us-east"}, SCOPE, Src(), sleep=lambda s: None)[
        "coverage"]
    assert [f["signal"] for f in cov["signals_failed"]] == ["sig1"]
    skipped = [s for s in cov["signals_skipped"] if s["reason"].startswith("reconnect")]
    assert [s["signal"] for s in skipped] == ["sig2", "sig3"]
    assert {s["reason"] for s in skipped} == {"reconnect required: mcp:Grafana"}


def test_a_capped_signal_is_kept_and_said_in_coverage():
    from boss_engine.vigil.series import Series, SeriesKey, SignalMeta

    class Src:
        name = "mcp:g"
        capped: dict = {}

        def capabilities(self):
            return Capabilities()

        def query_range(self, sq, start, end, step, dims=None):
            self.capped = {"sig0": "request cap reached"} if sq.id == "sig0" else {}
            t = np.arange(start - start % step + step, end + 1, step, dtype=np.int64)
            return [Series(SeriesKey(sq.id, "us-east", None), SignalMeta(), step, t,
                           np.ones(len(t)))]

    cov = pipeline.collect_region({"key": "us-east"}, SCOPE, Src(), sleep=lambda s: None)[
        "coverage"]
    assert cov["signals_capped"] == [{"signal": "sig0", "region": "us-east",
                                      "reason": "request cap reached"}]
    assert cov["status"] == "collected"


def test_colliding_panel_titles_use_the_target_letter_never_the_query():
    from boss_engine.vigil import report_links

    doc = {"problems": {"new": [], "ongoing": [], "recurring": []},
           "appendix": {"inconclusive": [], "rejected": []}, "pattern_shifts": [],
           "threshold_breaches": {"breaches": [], "spikes": []}}
    row_a = {"signal": "a", "start_ts": 1, "end_ts": 2}
    row_b = {"signal": "b", "start_ts": 1, "end_ts": 2}
    doc["pattern_shifts"] = [row_a, row_b]
    secret = 'sum(rate(x{host="db-prod-7.internal"}[5m]))'
    scope = {"signals": [{"id": "a", "panel_title": "Latency", "ref_id": "A", "query": secret},
                         {"id": "b", "panel_title": "Latency", "ref_id": "B", "query": "up"}]}
    report_links.attach(doc, scope)
    assert row_a["signal_title"] == "Latency · target A"
    assert row_b["signal_title"] == "Latency · target B"
    assert "db-prod" not in str(doc)
