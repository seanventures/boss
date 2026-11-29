from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from boss_engine.services import agent_identity, agent_loop, agents, connection_credentials, mcp_registry
from boss_engine.tools import mcp_read_tools
from boss_engine.tools.registry import ToolRegistry


@pytest.fixture
def configured(monkeypatch):
    server = {"id": "mcp_test", "name": "personal-docs", "enabled": True,
              "risk_tier": 0, "provenance": {"trusted": True}, "credential_policy": "per_user",
              "tools": [{"name": "confluence_search", "description": "Search pages",
                         "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}}}]}
    monkeypatch.setattr(mcp_registry, "list_mcp_servers", lambda *a, **kw: [server])
    monkeypatch.setattr(agents, "held_mcp_servers", lambda *a, **kw: [server])
    monkeypatch.setattr(agent_identity, "resolve_in", lambda *a: "helm" if a[-1] == "Helm" else None)
    principal = connection_credentials.CredentialPrincipal(person_id="usr_alice")
    monkeypatch.setattr(connection_credentials, "principal_from_context", lambda *a: principal)
    monkeypatch.setattr(mcp_registry, "auth_headers", lambda *a, **kw: {})
    calls = []

    def invoke(*args, **kwargs):
        calls.append(kwargs)
        return {"status": "succeeded", "result": {"output": {"content": []}, "receipt_id": "rcpt_test"}}

    monkeypatch.setattr(agent_loop, "_invoke_mcp_skill", invoke)

    @contextmanager
    def begin():
        yield object()

    return SimpleNamespace(begin=begin, settings=object()), server, calls


def read(ctx, **overrides):
    return mcp_read_tools.read(ctx, project_id="project", actor="orchestrator", args={
        "server_id": "mcp_test", "tool": "confluence_search", "arguments_json": '{"query":"design"}',
        "_role": "Helm", **overrides})


def test_discovery_and_execution_use_same_grant_and_executor(configured):
    ctx, server, calls = configured
    found = mcp_read_tools.discover(ctx, project_id="project", actor="orchestrator",
                                  args={"query": "confluence", "_role": "Helm"})
    assert found["tools"][0]["input_schema"] == server["tools"][0]["inputSchema"]
    assert read(ctx)["ok"]
    assert calls[0]["caller"] == "helm"
    assert calls[0]["credential_principal"].person_id == "usr_alice"


@pytest.mark.parametrize("change", ["disabled", "unreviewed", "write", "off", "ungranted"])
def test_fail_closed(configured, change):
    ctx, server, calls = configured
    if change == "disabled":
        server["enabled"] = False
    elif change == "unreviewed":
        server["provenance"]["trusted"] = False
    elif change == "write":
        server["risk_tier"] = 1
    elif change == "off":
        server["tool_policy"] = {"confluence_search": "off"}
    else:
        server["granted_tools"] = ["another_tool"]
    assert read(ctx)["status"] == "access_required"
    assert not calls


def test_unknown_role_never_becomes_operator(configured):
    ctx, _, calls = configured
    assert read(ctx, _role="unrecognized")["status"] == "access_required"
    assert not calls


def test_a_read_with_no_agent_reaches_nothing(configured):
    # No agent named used to mean every reviewed read in the project, called on the agent loop's
    # offer road that skips the server grant. A read is always some agent's, under its grant.
    ctx, _, calls = configured
    args = {"server_id": "mcp_test", "tool": "confluence_search", "arguments_json": '{"query":"design"}'}
    assert mcp_read_tools.read(ctx, project_id="project", actor="orchestrator", args=args)["status"] == "access_required"
    found = mcp_read_tools.discover(ctx, project_id="project", actor="orchestrator", args={"query": "confluence"})
    assert found["tools"] == []
    assert [b["reason"] for b in found["blocked"]] == ["agent_role_required"]
    assert not calls


def test_the_agent_is_the_caller_so_the_runtime_rechecks_its_grant(configured):
    ctx, _, calls = configured
    assert read(ctx)["ok"]
    assert calls[0]["caller"] == calls[0]["agent"] == "helm"
    assert calls[0].get("mcp_reach") is None


def test_discovery_identifies_actual_tier_blocker(configured):
    ctx, server, _ = configured
    server["risk_tier"] = 1
    result = mcp_read_tools.discover(ctx, project_id="project", actor="alice",
                                    args={"query": "confluence", "_role": "Helm"})
    assert result["tools"] == []
    assert result["blocked"][0]["reason"] == "read_only_tier_required"
    assert result["blocked"][0]["configured_tier"] == 1
    assert result["blocked"][0]["tool"] == "confluence_search"


def test_workflow_identity_cannot_become_unbounded_operator(configured, monkeypatch):
    ctx, _, calls = configured
    monkeypatch.setattr(connection_credentials, "principal_from_context", lambda *a:
                        connection_credentials.CredentialPrincipal(agent_id="agt_ungranted"))
    assert read(ctx, _role=None)["status"] == "access_required"
    assert not calls


@pytest.mark.parametrize("error", [connection_credentials.CredentialUnavailable,
                                   connection_credentials.CredentialNeedsReauth])
def test_missing_or_expired_auth_requires_reconnect(configured, monkeypatch, error):
    ctx, _, calls = configured

    def unavailable(*args, **kwargs):
        raise error("no credential")

    monkeypatch.setattr(mcp_registry, "auth_headers", unavailable)
    result = read(ctx)
    assert result["status"] == "authentication_required"
    assert result["retryable"] is False
    assert error.retryable is False
    assert not calls


def test_credentials_not_cached_between_users(configured, monkeypatch):
    ctx, _, calls = configured
    assert read(ctx)["ok"]
    monkeypatch.setattr(connection_credentials, "principal_from_context", lambda *a:
                        connection_credentials.CredentialPrincipal(person_id="usr_bob"))
    assert read(ctx)["ok"]
    assert [call["credential_principal"].person_id for call in calls] == ["usr_alice", "usr_bob"]


def test_registry_permission_and_model_cannot_choose_identity():
    registry = ToolRegistry()
    mcp_read_tools.register_mcp_read_tools(registry)
    spec = registry.get("read_mcp_tool")
    assert spec.permission == "skill:invoke"
    assert not {"_role", "person_id", "credential_principal"} & spec.parameters["properties"].keys()


def test_upstream_tool_error_is_not_a_successful_read(configured, monkeypatch):
    ctx, _, _ = configured
    monkeypatch.setattr(agent_loop, "_invoke_mcp_skill", lambda *a, **kw: {
        "status": "succeeded", "result": {"output": {"isError": True, "content": []}}})
    assert read(ctx)["ok"] is False


def test_shared_executor_preserves_credential_principal_and_policy_context(monkeypatch):
    principal = connection_credentials.CredentialPrincipal(person_id="usr_alice")
    seen = {}

    class Runtime:
        def __init__(self, settings):
            pass

        def invoke(self, *args, **kwargs):
            return kwargs["executor"]({"query": "design"})

    def call(*args, **kwargs):
        seen.update(kwargs)
        return {"receipt_id": "rcpt_test"}

    monkeypatch.setattr(agent_loop, "SkillRuntimeService", Runtime)
    monkeypatch.setattr(agent_loop.SkillExecutorContext, "tenant_scope", lambda self: ("org", "workspace"))
    monkeypatch.setattr(mcp_registry, "call_tool_with_receipt", call)
    agent_loop._invoke_mcp_skill(
        object(), object(), "project", {"id": "mcp_test", "risk_tier": 0},
        {"name": "search"}, {}, run_id="run_test", step=0, actor="orchestrator",
        agent="helm", caller="helm", credential_principal=principal)
    assert seen["credential_principal"] is principal
    assert seen["policy_context"] == {"role_key": "helm", "run_id": "run_test"}


def test_discovery_interleaves_sources_and_ranks_specific_operations(configured, monkeypatch):
    ctx, first, _ = configured
    first["tools"] = [{"name": f"lookup_{i}", "description": "Search records"} for i in range(40)]
    second = {**first, "id": "mcp_issues", "name": "jira", "tools": [{"name": "search_issues"}]}
    excluded = {**second, "id": "ungranted", "name": "private"}
    monkeypatch.setattr(mcp_registry, "list_mcp_servers", lambda *a: [first, second, excluded])
    monkeypatch.setattr(agents, "held_mcp_servers", lambda *a: [first, second])
    def lookup(query):
        return mcp_read_tools.discover(ctx, project_id="p", actor="alice",
                                      args={"query": query, "_role": "Helm"})
    all_reads = lookup("")
    assert all_reads["matched"] == 41 and len(all_reads["tools"]) == 30
    assert all_reads["servers"] == {"personal-docs": 40, "jira": 1}
    assert {tool["server"] for tool in all_reads["tools"][:2]} == {"personal-docs", "jira"}
    assert lookup("search issues")["tools"][0]["tool"] == "search_issues"
    assert all_reads["blocked"][0]["reason"] == "agent_server_grant_missing"


def test_personal_read_wait_is_scoped_to_personal_connections(configured):
    _, server, _ = configured
    settings = SimpleNamespace(mcp_personal_read_timeout_seconds=145)
    assert mcp_registry._personal_read_timeout(settings, server, "confluence_search") == 145
    server["credential_policy"] = "shared"
    assert mcp_registry._personal_read_timeout(settings, server, "confluence_search") is None


def test_declared_write_tier_excludes_operation_from_reads(configured):
    ctx, server, calls = configured
    server["tools"][0]["annotations"] = {"risk_tier": 2}
    assert read(ctx)["status"] == "access_required"
    assert not calls
    assert mcp_registry._personal_read_timeout(ctx.settings, server, "confluence_search") is None


def test_absent_jira_instance_does_not_blame_an_unrelated_grant(configured, monkeypatch):
    ctx, docs, _ = configured
    builtin = {**docs, "id": "sd", "name": "service-desk"}
    jira = {**docs, "id": "ji", "name": "jira-team", "tools": [{"name": "jira_search"}]}
    monkeypatch.setattr(mcp_registry, "list_mcp_servers", lambda *a: [docs, builtin, jira])
    monkeypatch.setattr(agents, "held_mcp_servers", lambda *a: [docs, jira])
    for args in ({"source": "Jira service", "query": "search"}, {"query": "Jira service search tool available to Helm"}):
        result = mcp_read_tools.discover(ctx, project_id="p", actor="alice", args={"_role": "Helm", **args})
        assert result["tools"] == result["blocked"] == []
        assert result["servers"] == {}


def test_a_tool_that_says_it_is_not_read_only_is_never_tier_zero_on_its_own(configured):
    # Review of #409: the MCP readOnlyHint is honoured. A tool that says it writes claims tier 1 on
    # a tier-0 server, so it drops out of the reads; only a person's explicit override lowers it.
    ctx, server, calls = configured
    server["tools"][0]["annotations"] = {"readOnlyHint": False}
    assert mcp_registry.declares_not_read_only(server, "confluence_search")
    assert mcp_registry.tool_tier(server, "confluence_search", mcp_registry._declared_tier(server, "confluence_search")) == 1
    assert read(ctx)["status"] == "access_required"
    assert not calls


def test_personal_reads_beyond_the_cap_are_deferred_before_any_receipt(monkeypatch):
    # Review of #409: a personal read holds its caller's connection while the person signs in,
    # so only a few may wait at once; one more is deferred before it touches the database.
    import threading
    from types import SimpleNamespace

    monkeypatch.setattr(mcp_registry, "_PERSONAL_READS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(mcp_registry, "_call_tool_with_receipt", lambda *a, **k: pytest.fail("no slot, no call"))
    server = {"credential_policy": "per_user", "risk_tier": 0, "tools": [{"name": "search"}]}
    settings = SimpleNamespace(mcp_personal_read_timeout_seconds=180)
    assert mcp_registry._PERSONAL_READS.acquire(blocking=False)
    with pytest.raises(mcp_registry.PersonalReadDeferred):
        mcp_registry.call_tool_with_receipt(None, settings, "p", server, "search", {},
                                            dedupe_key="k", tenant_scope=("o", "w"))
