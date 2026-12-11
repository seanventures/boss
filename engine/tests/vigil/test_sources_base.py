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


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data",
                                 "http://metadata.google.internal/x", "http://[fe80::1]/x"])
def test_metadata_addresses_are_never_sources(url):
    with pytest.raises(SourceUnreachable, match="metadata or link-local"):
        base.http_json(url)


class _Conn:
    def __init__(self, meta):
        self.meta = meta

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **k):
        meta = self.meta

        class R:
            def scalar(self_inner):
                return meta
        return R()


def test_a_secret_ref_is_bound_to_its_host(monkeypatch):
    from boss_engine.services import env_refs, secret_backends
    from boss_engine.services.telemetry_connectors import ConnectorCredentialRefused

    monkeypatch.delenv(env_refs.HOSTS_VAR, raising=False)
    resolved = []
    monkeypatch.setattr(secret_backends, "resolve_secret_ref",
                        lambda c, i, s, p: resolved.append(i) or "tok")
    # not listed anywhere: refused at construction, nothing resolved
    with pytest.raises(ConnectorCredentialRefused):
        base.secret_ref_auth(lambda: _Conn({}), None, "p1", "sr_1",
                             base_url="https://grafana.example.com", connector="grafana")
    # the reference's own allowed_hosts binds it
    meta = {"allowed_hosts": ["grafana.example.com"]}
    conn = _Conn(meta)
    auth = base.secret_ref_auth(lambda: conn, None, "p1", "sr_1",
                                base_url="https://grafana.example.com", connector="grafana")
    assert auth() == {"Authorization": "Bearer tok"} and resolved == ["sr_1"]
    # an operator entry under the connector binds it too; another host stays refused
    monkeypatch.setenv(env_refs.HOSTS_VAR, "grafana=grafana.example.com")
    with pytest.raises(ConnectorCredentialRefused):
        base.secret_ref_auth(lambda: _Conn({}), None, "p1", "sr_1",
                             base_url="https://evil.example.net", connector="grafana")
    # allowed_hosts withdrawn after construction: refused before the next resolution
    monkeypatch.delenv(env_refs.HOSTS_VAR, raising=False)
    conn.meta = {}
    with pytest.raises(ConnectorCredentialRefused):
        auth()
    assert resolved == ["sr_1"]
