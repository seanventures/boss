"""The built-in ``grafana_mcp`` metric profile: Vigil reads Prometheus through Grafana's official
MCP server (grafana/mcp-grafana). Requests are checked against the server's own tool schemas and
answers are the server's real sample answers (fixtures/grafana_mcp, captured from mcp-grafana
2.4.0)."""
from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path

import pytest

from boss_engine.vigil.sources.base import SignalQuery, SourceBadQuery
from boss_engine.vigil.sources.governed_mcp import (BUILT_IN, GovernedSource, StandardProfile,
                                                    installed_profiles, profile_for)
from boss_engine.vigil.sources.grafana_mcp import GrafanaMcpProfile, check_options, rfc3339

FIX = Path(__file__).parent / "fixtures" / "grafana_mcp"
SAMPLES = json.loads((FIX / "samples.json").read_text())
SCHEMAS = json.loads((FIX / "tool-schemas.json").read_text())


def _conforms(tool: str, args: dict) -> None:
    """The arguments fit the server's own input schema (names, required, types)."""
    schema = SCHEMAS[tool]["inputSchema"]
    props = schema["properties"]
    assert set(args) <= set(props), set(args) - set(props)
    assert set(schema.get("required", [])) <= set(args)
    kinds = {"string": str, "integer": int, "array": list}
    for k, v in args.items():
        want = props[k].get("type")
        if want in kinds:
            assert isinstance(v, kinds[want]) and not isinstance(v, bool), (k, v)


def _ts(text: str) -> int:
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


PROFILE = GrafanaMcpProfile({"datasource_uid": "vm"})


def test_it_is_built_in_and_made_with_its_options():
    assert "grafana_mcp" in BUILT_IN and installed_profiles()[:2] == ["standard", "grafana_mcp"]
    got = profile_for("grafana_mcp", {"datasource_uid": "vm"})
    assert isinstance(got, GrafanaMcpProfile) and got.datasource_uid == "vm"
    assert isinstance(profile_for("standard"), StandardProfile)
    with pytest.raises(ValueError):
        profile_for("standard", {"datasource_uid": "vm"})


@pytest.mark.parametrize("options", [None, {}, {"datasource_uid": ""},
                                     {"datasource_uid": "a b"}, {"datasource_uid": "x" * 65},
                                     {"datasource_uid": "vm", "token": "x"}])
def test_profile_options_are_validated(options):
    with pytest.raises(ValueError):
        check_options(options)
    with pytest.raises(ValueError):
        profile_for("grafana_mcp", options)


def test_an_entry_point_profile_without_options_still_works(monkeypatch):
    from boss_engine.vigil.sources import governed_mcp

    class Old:
        def dashboard(self, d):
            return d

    class Point:
        name = "legacy"

        def load(self):
            return Old

    monkeypatch.setattr(governed_mcp, "entry_points", lambda **k: [Point()])
    assert isinstance(profile_for("legacy"), Old)
    with pytest.raises(ValueError, match="takes no profile options"):
        profile_for("legacy", {"datasource_uid": "vm"})


def test_a_range_request_is_built_like_the_prometheus_source():
    sq = SignalQuery(id="rps", query='sum by (region) (rate(http_requests_total{job="$job"}'
                                      '[$__rate_interval]))', variables={"job": "edge"})
    (args,) = list(PROFILE.requests(sq, 1_796_904_000, 1_796_907_600, 300, {"region": "eu-west-1"}))
    _conforms("query_prometheus", args)
    assert args["datasourceUid"] == "vm" and args["queryType"] == "range"
    assert args["stepSeconds"] == 300 and isinstance(args["stepSeconds"], int)
    assert (args["startTime"], args["endTime"]) == ("2026-12-10T12:00:00Z", "2026-12-10T13:00:00Z")
    assert 'job="edge"' in args["expr"] and 'region="eu-west-1"' in args["expr"]
    assert "$" not in args["expr"]


def test_unresolved_template_variables_are_refused():
    with pytest.raises(SourceBadQuery, match="without a value: cluster"):
        list(PROFILE.requests(SignalQuery(id="x", query="up{cluster=\"$cluster\"}"), 0, 3600, 60,
                              None))


def test_a_long_range_is_chunked_under_the_point_cap():
    sq = SignalQuery(id="up", query="up")
    end = 60 * 30_000
    got = list(PROFILE.requests(sq, 0, end, 60, None))
    assert len(got) == 3
    for a in got:
        n = (_ts(a["endTime"]) - _ts(a["startTime"])) // 60 + 1
        assert n <= PROFILE.max_points
    assert _ts(got[0]["startTime"]) == 0 and _ts(got[-1]["endTime"]) == end
    assert all(_ts(b["startTime"]) == _ts(a["endTime"]) + 60 for a, b in zip(got, got[1:]))


def test_the_real_answer_maps_to_series_and_skips_nan_and_inf():
    resp = json.loads(json.dumps(SAMPLES["query_prometheus_sample"]))
    resp["data"][0]["values"] += [[1796907900, "NaN"], [1796908200, "+Inf"]]
    resp["data"].append({"metric": {"__name__": "x", "region": "eu-west-1"},
                         "values": [[1796904000, "1"]]})
    got = PROFILE.series(resp, {})
    first, second = got["series"]
    assert first["labels"] == {} and len(first["points"]) == 13
    assert first["points"][0] == [1796904000.0, pytest.approx(18081.5133333)]
    assert all(math.isfinite(v) for _t, v in first["points"])
    assert second["labels"] == {"region": "eu-west-1"}


@pytest.mark.parametrize("answer", ["Error: bad expression", {"error": "parse error at 3"},
                                    {"status": "error", "error": "timeout"},
                                    {"warnings": ["datasource is not ready"]},
                                    {"data": [{"metric": {}}]},
                                    {"data": [{"metric": {}, "values": [[1, "x"]]}]}])
def test_grafana_errors_and_warnings_are_source_errors(answer):
    with pytest.raises(SourceBadQuery):
        PROFILE.series(answer, {})


def test_datasources_are_listed_prometheus_only_default_first():
    rows = {"datasources": [
        {"uid": "loki1", "name": "Logs", "type": "loki", "isDefault": False},
        {"uid": "prom2", "name": "Another", "type": "prometheus", "isDefault": False},
        *SAMPLES["list_datasources"]["datasources"]]}
    got = GrafanaMcpProfile.datasources(rows)
    assert [d["uid"] for d in got] == ["vm", "prom2"] and got[0]["default"] is True
    tool, args = GrafanaMcpProfile.datasources_request()
    assert tool == "list_datasources"
    _conforms(tool, args)


def test_dashboards_unwrap_the_dashboard_field():
    assert PROFILE.dashboard_args("abc") == {"uid": "abc"}
    _conforms("get_dashboard_by_uid", PROFILE.dashboard_args("abc"))
    assert PROFILE.dashboard({"dashboard": {"uid": "abc"}, "meta": {}}) == {"uid": "abc"}


def _source(read):
    """A governed source with the grafana_mcp profile whose transport is ``read``."""
    src = GovernedSource.__new__(GovernedSource)
    from boss_engine.vigil.sources.base import RateLimiter
    from boss_engine.vigil.sources.mcp import McpMetricSource

    McpMetricSource.__init__(src, None, None, "ops", {"id": "g"}, "query_prometheus",
                             tenant_scope=("", "ops"))
    src.profile, src.dashboard_tool, src.workflow_run = PROFILE, "get_dashboard_by_uid", None
    src._limiter = RateLimiter(1e6)
    src._read = read
    return src


def test_region_discovery_goes_through_the_label_values_hook():
    seen = []

    def read(tool, args):
        seen.append((tool, args))
        return ["eu-west-1", "na-east-1", "eu-west-1", ""]

    src = GovernedSource.__new__(GovernedSource)
    src.profile, src.name = PROFILE, "mcp:g"
    src._read = read
    assert src.label_values("region", 'up{job="edge"}') == ["eu-west-1", "na-east-1"]
    tool, args = seen[0]
    assert tool == "list_prometheus_label_values"
    _conforms(tool, args)
    assert args["labelName"] == "region" and args["matches"] == ['up{job="edge"}']
    assert _ts(args["endRfc3339"]) - _ts(args["startRfc3339"]) == 7 * 86400
    with pytest.raises(SourceBadQuery):
        src.label_values("not a label")
    # A profile without the hook says so rather than failing somewhere else.
    src.profile = StandardProfile()
    with pytest.raises(SourceBadQuery, match="cannot list label values"):
        src.label_values("region")


def test_a_chunked_read_is_one_series_per_key():
    sample = SAMPLES["query_prometheus_sample"]

    def read(tool, args):
        lo, hi, step = _ts(args["startTime"]), _ts(args["endTime"]), args["stepSeconds"]
        return {"data": [{"metric": {"region": "a"},
                          "values": [[t, "1"] for t in range(lo, hi + 1, step)]}]}

    src = _source(read)
    src.profile = GrafanaMcpProfile({"datasource_uid": "vm"})
    src.profile.max_points = 10
    got = src.query_range(SignalQuery(id="s", query="up"), 0, 300 * 25, 300)
    assert len(got) == 1 and int((got[0].v == 1).sum()) == 26
    assert sample["data"]  # the fixture is the real answer's shape


def test_the_sample_answer_reads_end_to_end_through_the_governed_source():
    src = _source(lambda tool, args: SAMPLES["query_prometheus_sample"])
    got = src.query_range(SignalQuery(id="rps", query="sum(rate(x[5m]))"), 1796904000,
                          1796907600, 300)
    assert len(got) == 1 and int((~__import__("numpy").isnan(got[0].v)).sum()) == 13


def test_rfc3339_is_utc_z():
    assert rfc3339(0) == "1970-01-01T00:00:00Z"


def test_every_caller_makes_the_profile_with_the_sources_options():
    """A profile built without the source's options fails (grafana_mcp needs its datasource):
    the report links and the dashboard import must pass them, as the source does."""
    from boss_engine.vigil import report_links

    src = {"kind": "mcp", "config": {"profile": "grafana_mcp",
                                     "profile_options": {"datasource_uid": "vm"},
                                     "grafana_url": "https://grafana.example.com"}}
    got = report_links.dashboard_context(src, {"dashboard_uid": "abc"}, ["eu-west-1"])
    assert got["url"].startswith("https://grafana.example.com/d/abc")
    import ast
    import inspect

    from boss_engine.vigil import tasks
    calls = [n for n in ast.walk(ast.parse(inspect.getsource(tasks)))
             if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "profile_for"]
    assert calls and all(len(c.args) == 2 for c in calls)



def test_options_go_only_to_a_factory_that_names_them(monkeypatch):
    """A legacy profile's own parameter (timeout) never receives the source's options."""
    from boss_engine.vigil.sources import governed_mcp

    class Legacy:
        def __init__(self, timeout=30):
            self.timeout = timeout

    class Modern:
        def __init__(self, options=None, timeout=30):
            self.options, self.timeout = options, timeout

    class Point:
        def __init__(self, cls):
            self.cls = cls

        def load(self):
            return self.cls

    monkeypatch.setattr(governed_mcp, "entry_points",
                        lambda name=None, **k: [Point(Legacy if name == "legacy" else Modern)])
    assert profile_for("legacy").timeout == 30
    with pytest.raises(ValueError, match="takes no profile options"):
        profile_for("legacy", {"datasource_uid": "vm"})
    got = profile_for("modern", {"x": 1})
    assert got.options == {"x": 1} and got.timeout == 30


def test_an_all_variable_in_an_equality_matcher_is_read_as_a_regex():
    from boss_engine.vigil.sources.base import expand_variables
    from boss_engine.vigil.sources_config import all_as_regex

    q = all_as_regex('sum(rate(x{region="$region", job="${job}", code!="5xx"}[5m]))')
    assert q == 'sum(rate(x{region=~"$region", job=~"${job}", code!="5xx"}[5m]))'
    got = expand_variables(q, {"region": "$__all", "job": "$__all"})
    assert 'region=~".*"' in got and 'job=~".*"' in got


def test_a_test_that_falls_back_says_why_redacted(monkeypatch):
    from boss_engine.vigil import sources_config as sc

    asked = []

    class Src:
        def query_range(self, sq, start, end, step):
            asked.append(sq.query)
            if sq.query != "count(up)":
                raise SourceBadQuery("parse error near token=abc123secret at 10.0.0.12")
            return []

    monkeypatch.setattr(sc, "build", lambda *a, **k: Src())
    monkeypatch.setattr(sc, "test_query", lambda *a: ('up{region=~"$region"}', {"region": "$__all"}))
    got = sc.test_source(None, None, "org", "vs_x", now=7200)
    assert asked == ['up{region=~"$region"}', "count(up)"] and got["query"] == "count(up)"
    assert got["fell_back"].startswith("fell back to count(up): parse error")
    assert "10.0.0.12" not in got["fell_back"]
