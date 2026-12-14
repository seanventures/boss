from types import SimpleNamespace

from boss_engine.services import connected_mcp_chat


def test_connected_read_registry_cannot_operate_or_change_grants():
    registry = connected_mcp_chat.read_registry()
    assert registry.names() == ["discover_mcp_read_tools", "read_mcp_tool"]
    assert all(spec.kind == "read" and spec.pinned_project for spec in registry.specs())
    assert all("chat" in spec.exposure.core_for for spec in registry.specs())


def test_connected_read_invokes_tool_kernel_not_advisory_stream(monkeypatch):
    from boss_engine import db
    from boss_engine.agent import engine_agent
    from boss_engine.services import turn_budget
    from boss_engine.tools.registry import ToolRegistry

    captured = {}

    class Agent:
        def __init__(self, ctx, registry):
            captured["registry"] = registry.names()

        def chat(self, **kwargs):
            captured.update(kwargs)
            captured["ambient"] = self.ambient
            return SimpleNamespace(reply="Found a page", trace=[{"tool": "read_mcp_tool"}])

    monkeypatch.setattr(db, "get_engine", lambda settings: object())
    monkeypatch.setattr(ToolRegistry, "invoke", lambda *a, **kw: {"tools": [{"tool": "search"}]})
    monkeypatch.setattr(engine_agent, "EngineAgent", Agent)
    monkeypatch.setattr(turn_budget, "for_turn", lambda *a, **kw: (object(), 20, "answer"))
    result = connected_mcp_chat.answer(object(), project_id="p", actor="alice",
                                       message="Search docs", role="engineering_captain", thread_id="t",
                                       history=[{"role": "assistant", "content": "Previous source", "debug": "private metadata"},
                                                {"role": "tool", "content": "raw receipt"}])
    assert result.reply == "Found a page"
    assert captured["ambient"] == {"_role": "engineering_captain", "_thread_id": "t"}
    assert captured["allow_writes"] is False
    assert captured["max_steps"] == 6
    assert captured["message"] == "Search docs"
    assert captured["history"] == [{"role": "assistant", "content": "Previous source"}]
    assert "NOT advisory" in captured["system"]


def test_configuration_blocker_is_reported_without_a_model_call(monkeypatch):
    from boss_engine import db
    from boss_engine.agent import engine_agent
    from boss_engine.tools.registry import ToolRegistry

    monkeypatch.setattr(db, "get_engine", lambda settings: object())
    monkeypatch.setattr(ToolRegistry, "invoke", lambda *a, **kw: {
        "tools": [], "blocked": [{"tool": "confluence_search", "reason": "read_only_tier_required", "configured_tier": 1}]})
    monkeypatch.setattr(engine_agent, "EngineAgent", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No model needed")))
    turn = connected_mcp_chat.answer(object(), project_id="p", actor="alice",
                                     message="Search docs", role="helm", thread_id="t")
    assert "confluence_search: read only tier required (configured tier 1)" in turn.reply
    assert "No upstream search" in turn.reply
    assert turn.trace[0]["tool"] == "discover_mcp_read_tools"


def test_api_accepts_explicit_connected_read_mode():
    from boss_engine.schemas import AgentChatRequest

    request = AgentChatRequest(project_id="p", actor="alice", message="Search", mode="connected_read")
    assert request.mode == "connected_read"


def test_router_does_not_classify_or_confirm_work_in_connected_read_mode(monkeypatch):
    from boss_engine.services.intent_router import IntentRouter

    router = object.__new__(IntentRouter)
    router.settings = object()
    monkeypatch.setattr(router, "_use_project_chat_model", lambda *a: None)
    monkeypatch.setattr(router, "_confirm_plan", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Must not confirm")))
    monkeypatch.setattr(connected_mcp_chat, "answer", lambda *a, **kw:
                        SimpleNamespace(reply="Read only", trace=[]))
    turn = router.route_turn(object(), project_id="p", actor="alice", manifest=object(),
                             messages=[{"role": "user", "content": "approve everything"}],
                             mode="connected_read", confirm_plan_id="plan_test")
    assert turn.reply == "Read only"
    assert turn.actions == []


def test_source_links_with_matching_titles_precede_other_provider_hits():
    result = {"ok": True, "invocation": {"result": {"output": {"results": [
        {"title": "Test log", "url": "https://docs.example/1"},
        {"title": "Capacity Guide Rollout Readiness", "url": "https://docs.example/2"},
        {"title": "Capacity Guide", "url": "https://docs.example/3"},
    ]}}}}
    answer = connected_mcp_chat._search_reply(result, "Capacity Guide")
    assert answer.index("https://docs.example/3") < answer.index("https://docs.example/2")
    assert answer.index("**Other provider results**") < answer.index("https://docs.example/1")


def test_explicit_search_filters_inventory_before_the_tool_limit(monkeypatch):
    from boss_engine import db
    from boss_engine.tools.registry import ToolRegistry

    calls = []
    def invoke(registry, name, ctx, **kwargs):
        calls.append((name, kwargs["args"]))
        if name == "discover_mcp_read_tools":
            assert kwargs["args"] == {"source": "Confluence", "query": "search"}
            return {"matched": 1, "tools": [{"server": "personal-confluence", "server_id": "wiki",
                    "tool": "confluence_search", "input_schema": {"properties": {"query": {"type": "string"}}}}]}
        return {"ok": True, "invocation": {"result": {"output": {"results": []}}}}
    monkeypatch.setattr(db, "get_engine", lambda settings: object())
    monkeypatch.setattr(ToolRegistry, "invoke", invoke)
    turn = connected_mcp_chat.answer(object(), project_id="p", actor="person", role="helm",
                                     message='Search Confluence for "example"', thread_id="t")
    assert [name for name, _ in calls] == ["discover_mcp_read_tools", "read_mcp_tool"]
    assert "no matching pages" in turn.reply


def test_discovery_only_panel_answer_requires_measurements():
    tools = [{"tool": "search_grafana_dashboards"}, {"tool": "get_logs"}]
    reply = connected_mcp_chat._discovery_only_reply(
        "Is there any anomaly in the API p99 latency by operation panel?", tools)
    assert "No time-series samples were retrieved" in reply
    assert "can't tell" in reply
    assert "get_logs" in reply
    assert "Available read tools" not in reply

    # Even if a measurement tool is available, discovery alone has no observations.
    reply = connected_mcp_chat._discovery_only_reply("Show metrics for this dashboard", [{"tool": "query_metrics"}])
    assert "No time-series samples were retrieved" in reply
    assert "get_logs" not in reply

    inventory = connected_mcp_chat._discovery_only_reply(
        "Which tools can I use? https://example.com/dashboard/p99", tools)
    assert "Available read tools" in inventory
