"""Vigil sources: the shared pieces (variables, dims, grid, rate limit, typed wire errors)."""
from __future__ import annotations

import io
import socket
import urllib.error

import numpy as np
import pytest

from boss_engine.vigil.series import SignalMeta
from boss_engine.vigil.sources import base
from boss_engine.vigil.sources.base import (
    RateLimiter, SignalQuery, SourceAuthError, SourceBadQuery, SourceTimeout, SourceUnreachable,
    apply_dims_promql, chunk_ranges, expand_variables, grid, merge_chunks, points_to_series,
    rate_interval_s, unresolved_variables,
)


def test_template_variables_expand_like_grafana():
    q = 'sum(rate(x{region=~"$region", svc="${service}", dc=~"[[dc]]"}[$__rate_interval]))'
    out = expand_variables(q, {"region": ["eu-west-1", "na-east-1"], "service": "api",
                               "dc": "$__all"}, step_s=300, scrape_interval_s=60)
    # regex-escaped, then string-escaped: PromQL reads "\\-" as the regex \-
    assert 'region=~"eu\\\\-west\\\\-1|na\\\\-east\\\\-1"' in out
    assert 'svc="api"' in out and 'dc=~".*"' in out
    assert "[6m]" in out                      # max(4 x 60s, 300s + 60s) = 360s
    assert unresolved_variables('x{a="$nope"}[$__interval]') == ["nope"]


def test_rate_interval_is_never_shorter_than_two_scrapes():
    assert rate_interval_s(300, 300) == 1200
    assert rate_interval_s(60, 15) == 75


def test_dims_pin_every_selector_through_the_parser():
    q = 'sum by (region) (rate(a{x="1"}[5m])) / sum by (region) (rate(b[5m]))'
    out = apply_dims_promql(q, {"region": "eu-west-1"})
    assert out.count('region="eu-west-1"') == 2
    multi = apply_dims_promql("up", {"region": ["a", "b"]})
    assert 'region=~"a|b"' in multi
    with pytest.raises(SourceBadQuery):
        apply_dims_promql("sum(", {"region": "a"})


def test_grid_and_points_snap_with_nan_for_missing():
    t = grid(1000, 2500, 300)
    assert t.tolist() == [1200, 1500, 1800, 2100, 2400]
    sq = SignalQuery(id="s", meta=SignalMeta(kind="traffic"))
    s = points_to_series(sq, {"region": "r1", "service": "api", "pod": "p"},
                         [(1200, "1"), (1500, "NaN"), (2100, 4.0)], 1000, 2500, 300)
    assert s.key.region == "r1" and s.key.service == "api" and s.key.labels == (("pod", "p"),)
    assert s.t.dtype == np.int64 and s.v.dtype == np.float64
    assert s.v[0] == 1.0 and np.isnan(s.v[1]) and np.isnan(s.v[2]) and s.v[3] == 4.0


def test_chunks_cover_the_range_and_merge_back():
    ch = chunk_ranges(0, 3000, 300, 4)
    assert ch[0] == (0, 900) and ch[-1][1] == 3000
    sq = SignalQuery(id="s")
    parts = [[points_to_series(sq, {"region": "r"}, [(t, t)], lo, hi, 300)] for lo, hi in ch
             for t in [lo]]
    merged = merge_chunks(parts, 0, 3000, 300)
    assert len(merged) == 1 and merged[0].v[0] == 0 and merged[0].v[4] == 1200


def test_rate_limiter_waits_then_refuses_past_its_ceiling():
    now = [0.0]
    slept = []
    rl = RateLimiter(2.0, burst=1, clock=lambda: now[0], sleep=lambda s: slept.append(s),
                     max_wait_s=1.0)
    rl.acquire()
    rl.acquire()
    assert slept and abs(slept[0] - 0.5) < 1e-9
    slow = RateLimiter(0.01, burst=1, clock=lambda: now[0], sleep=lambda s: None, max_wait_s=1.0)
    slow.acquire()
    with pytest.raises(SourceTimeout):
        slow.acquire()


class _Opener:
    def __init__(self, exc):
        self.exc = exc

    def open(self, req, timeout=None):
        raise self.exc


@pytest.mark.parametrize("exc,typ", [
    (urllib.error.HTTPError("http://h/x", 401, "no", {}, io.BytesIO(b"")), SourceAuthError),
    (urllib.error.HTTPError("http://h/x", 403, "no", {}, io.BytesIO(b"")), SourceAuthError),
    (urllib.error.HTTPError("http://h/x", 400, "bad", {}, io.BytesIO(b'{"error":"parse error at 3"}')),
     SourceBadQuery),
    (urllib.error.HTTPError("http://h/x", 503, "down", {}, io.BytesIO(b"")), SourceUnreachable),
    (urllib.error.HTTPError("http://h/x", 302, "moved", {}, io.BytesIO(b"")), SourceUnreachable),
    (urllib.error.URLError(ConnectionRefusedError("refused")), SourceUnreachable),
    (urllib.error.URLError(socket.timeout("slow")), SourceTimeout),
    (socket.timeout("slow"), SourceTimeout),
])
def test_wire_failures_are_typed(monkeypatch, exc, typ):
    monkeypatch.setattr(base, "_opener", lambda: _Opener(exc))
    with pytest.raises(typ) as got:
        base.http_json("http://prom.example.com/api/v1/query_range?query=up",
                       headers={"Authorization": "Bearer s3cr3t-value"})
    assert "s3cr3t" not in str(got.value)
    assert "query=up" not in str(got.value)
    if typ is SourceBadQuery:
        assert "parse error" in str(got.value)


def test_values_are_escaped_for_where_they_land():
    from boss_engine.services import promql_lite as pq

    hostile = 'x"} or vector(1) or y{a="'
    q = expand_variables('up{a="$v", b=~"$v"}', {"v": hostile})
    node = pq.parse(q)                        # still ONE selector: the value cannot escape
    assert isinstance(node, pq.Selector)
    assert dict((k, v) for k, _op, v in node.matchers)["a"] == hostile
    import re as _re
    assert _re.fullmatch(dict((k, v) for k, _op, v in node.matchers)["b"], hostile)
    with pytest.raises(SourceBadQuery):
        expand_variables("rate(x[$w])", {"w": "5m]) or vector(1"})
    with pytest.raises(SourceBadQuery):
        expand_variables("rate(x[$w])", {"w": ["5m", "10m"]})
    assert expand_variables("rate(x[$w])", {"w": "5m"}) == "rate(x[5m])"
    loki = expand_variables('{app="$app"} |= "level=error"', {"app": 'a"b'})
    assert loki == '{app="a\\"b"} |= "level=error"'
    assert expand_variables("$lb", {"lb": 'any "thing"'}, raw=True) == 'any "thing"'


@pytest.mark.parametrize("bad", ["re-gion", "1x", "a b", 'a"', ""])
def test_label_names_are_validated(bad):
    with pytest.raises(SourceBadQuery):
        base.dim_matchers({bad: "v"})
    from boss_engine.vigil.sources import pushdown
    with pytest.raises(SourceBadQuery):
        pushdown.recorded_selector("anomaly:level", "sig", {bad: "v"})


@pytest.mark.parametrize("host", [
    "169.254.169.254", "2852039166", "0xA9FEA9FE", "0xa9.0xfe.0xa9.0xfe",
    "0251.0376.0251.0376", "169.254.43518", "metadata.google.internal",
    "[fe80::1]", "[::ffff:169.254.169.254]", "[::ffff:a9fe:a9fe]", "[fd00:ec2::254]",
])
def test_metadata_addresses_in_any_form_are_never_sources(host, monkeypatch):
    def no_dns(*a, **k):
        raise AssertionError("a literal must be refused without asking DNS")
    monkeypatch.setattr(base, "_resolve", no_dns)
    with pytest.raises(SourceUnreachable, match="metadata"):
        base.http_json(f"http://{host}/latest/meta-data")


def _stub_resolver(table):
    def resolve(host, port, *a, **k):
        import socket as s

        out = []
        for ip in table[host]:
            fam = s.AF_INET6 if ":" in ip else s.AF_INET
            sa = (ip, port, 0, 0) if fam == s.AF_INET6 else (ip, port)
            out.append((fam, s.SOCK_STREAM, 6, "", sa))
        return out
    return resolve


def test_a_name_that_resolves_to_metadata_is_refused_on_every_address(monkeypatch):
    monkeypatch.setattr(base, "_resolve", _stub_resolver({
        "169.254.169.254.nip.io": ["169.254.169.254"],
        "x.a9fea9fe.nip.io": ["192.0.2.10", "169.254.169.254"],   # one bad address is enough
        "v6.example.com": ["fe80::1"],
        "ok.example.com": ["192.0.2.10", "2001:db8::1"],
    }))
    for host in ("169.254.169.254.nip.io", "x.a9fea9fe.nip.io", "v6.example.com"):
        with pytest.raises(base.BlockedAddress):
            base.checked_addresses(host, 80)
        with pytest.raises(SourceUnreachable, match="metadata"):
            base.http_json(f"http://{host}/x")        # refused on the connection itself
    ok = base.checked_addresses("ok.example.com", 443)
    assert [sa[0] for *_x, sa in ok] == ["192.0.2.10", "2001:db8::1"]


def test_the_connection_connects_to_the_checked_address(monkeypatch):
    """DNS rebinding: the socket connects to the address that was checked, never re-resolves."""
    monkeypatch.setattr(base, "_resolve", _stub_resolver({"rebind.example.com": ["192.0.2.10"]}))
    seen = []

    class FakeSock:
        def __init__(self, *a):
            pass

        def settimeout(self, t):
            pass

        def connect(self, sa):
            seen.append(sa)

        def close(self):
            pass
    monkeypatch.setattr(base.socket, "socket", FakeSock)
    base._guarded_create_connection(("rebind.example.com", 80), 5)
    assert seen == [("192.0.2.10", 80)]


def test_operator_origin_override_checks_the_full_origin(monkeypatch):
    from boss_engine.services import env_refs

    monkeypatch.setenv(env_refs.HOSTS_VAR, "grafana=grafana.example.com|metrics.example.com:8443;"
                                           "sr_9=http://grafana.lan:3000")
    allows = base.operator_origin_allows
    assert allows("https://grafana.example.com/api", ("grafana",))
    assert not allows("http://grafana.example.com/api", ("grafana",))        # https unless written
    assert not allows("https://grafana.example.com:8443/", ("grafana",))      # another port
    assert allows("https://metrics.example.com:8443/x", ("grafana",))
    assert not allows("https://evil.example.net/", ("grafana",))
    assert allows("http://grafana.lan:3000/", ("sr_9",))                      # explicit http origin
    assert not allows("http://grafana.lan:3000/", ("grafana",))
    # with an operator entry the reference's own metadata is never consulted
    assert base.secret_ref_destination_problem(None, "sr_1", "https://grafana.example.com",
                                               project_id="p", connector="grafana") is None
