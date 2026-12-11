"""Vigil MCP source: series JSON from a tool, through the governed MCP door."""
from __future__ import annotations

import json

import numpy as np
import pytest

from boss_engine.services import mcp_registry
from boss_engine.vigil.sources.base import SignalQuery, SourceBadQuery
from boss_engine.vigil.sources.mcp import McpMetricSource

T0 = 1_765_000_200
SERVER = {"id": "mcp_metrics", "name": "metrics", "url": "https://mcp.example.com"}


@pytest.fixture()
def calls(monkeypatch):
    seen = []

    def fake(connection, settings, project_id, server, tool, inputs, **kw):
        seen.append({"tool": tool, "inputs": inputs, **kw})
        if tool == "get_series":
            payload = {"series": [
                {"labels": {"region": "eu-west-1", "service": "api"},
                 "points": [[T0 * 1000, 1.0], [(T0 + 300) * 1000, None]],
                 "volume": [[T0, 40]]},
                {"labels": {"region": "na-east-1"}, "t": [T0 + 300], "v": ["2.5"]}]}
            return {"output": {"content": [{"type": "text", "text": json.dumps(payload)}]},
                    "receipt_id": "rcpt_1"}
        if tool == "regions":
            return {"output": {"structuredContent": {"values": ["b", "a", ""]}}}
        if tool == "broken":
            return {"output": {"content": [{"type": "text", "text": "oops"}]}}
        raise RuntimeError("MCP server metrics refused: unreviewed")
    monkeypatch.setattr(mcp_registry, "call_tool_with_receipt", fake)
    return seen


def _src(**kw):
    return McpMetricSource(object(), object(), "p1", SERVER, kw.pop("tool", "get_series"),
                           tenant_scope=("org", "ws"), label_tool="regions",
                           rate_limit_per_s=1000, run_key="run1", **kw)


def test_series_json_becomes_contract_series(calls):
    got = _src().query_range(SignalQuery(id="rps", query="edge_rps"), T0, T0 + 300, 300,
                             dims={"region": ["eu-west-1", "na-east-1"]})
    assert [s.key.region for s in got] == ["eu-west-1", "na-east-1"]
    assert got[0].v[0] == 1.0 and np.isnan(got[0].v[1]) and got[0].volume[0] == 40
    assert got[1].v[1] == 2.5
    c = calls[0]
    assert c["inputs"] == {"query": "edge_rps", "start": T0, "end": T0 + 300, "step_s": 300,
                           "dims": {"region": ["eu-west-1", "na-east-1"]}}
    assert c["dedupe_key"].startswith("vigil:run1:mcp_metrics:get_series:")
    assert c["tenant_scope"] == ("org", "ws") and c["agent"] == "vigil"


def test_label_values_and_errors(calls):
    assert _src().label_values("region") == ["a", "b"]
    with pytest.raises(SourceBadQuery, match="not JSON"):
        _src(tool="broken").query_range(SignalQuery(id="s", query="q"), T0, T0, 300)
    with pytest.raises(SourceBadQuery, match="unreviewed"):
        _src(tool="refused").query_range(SignalQuery(id="s", query="q"), T0, T0, 300)
