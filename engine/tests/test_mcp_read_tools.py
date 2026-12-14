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

def test_ranked_catalog_reaches_every_granted_tool_and_update():
    toolset = object.__new__(agent_loop.AgentStepToolSet)
    names = [f"mcp_test_read_{i}" for i in range(51)] + ["mcp_jira_update_issue"]
    toolset.mcp_catalog = {name: {"function": {"name": name, "description": ""}} for name in names}
    assert toolset.catalog_page("update issue", 0)["tools"] == ["mcp_jira_update_issue"]
    pages = [toolset.catalog_page("", i)["tools"] for i in range(0, len(names), 12)]
    assert [name for page in pages for name in page] == sorted(names)


def test_connected_write_holds_arguments_and_rechecks_tool_grant(configured, monkeypatch):
    ctx, server, calls = configured
    name = "mcp_tickets_jira_update_issue"
    tool = {"name": "jira_update_issue", "x-boss-access": "write"}
    server.update(url="https://tickets.example/mcp", tools=[tool], granted_tools=[tool["name"]])
    flags = {"agent_step": {"role_key": "helm", "mcp_server_ids": [server["id"]]}}
    run = {"project_id": "p", "finalize_ctx": flags, "step": 1}
    toolset = object.__new__(agent_loop.AgentStepToolSet)
    vars(toolset).update(connection=None, settings=ctx.settings, run=run, run_id="run_fixture",
                         project_id="p", task_id=None, mcp_map={name: (server, tool)}, skill_map={},
                         repo_map={}, openai_schemas=[], occupied=set(), skill_resolution={}, bounded=True,
                         threshold=3, on_demand_loader=None, waiter=None, dev_autonomy=True)
    monkeypatch.setattr(agent_loop, "_open_hold_interrupt", lambda *args, **kwargs: "decision_fixture")
    monkeypatch.setattr(agent_loop, "emit_event", lambda *args, **kwargs: None)
    args = {"key": "TEST-1", "summary": "Changed"}
    result, held, _ = toolset.dispatch(name, args, step=1, flags=flags, ledger=agent_loop.Ledger.load(None))
    assert result["status"] == "deferred_for_approval"
    assert held["decision_id"] == "decision_fixture" and held["args"] == args and not calls
    server["granted_tools"] = ["read_ticket"]
    refused = agent_loop._execute_approved(None, ctx.settings, run, "run_fixture", held, "decision_fixture")
    assert refused["status"] == "denied" and not calls
    server["granted_tools"] = [tool["name"]]
    monkeypatch.setattr(agent_loop, "auth_headers", lambda *args: {})
    monkeypatch.setattr(agent_loop, "MCPClient", lambda settings: SimpleNamespace(list_tools=lambda *a, **kw: [tool]))
    result = agent_loop._execute_approved(None, ctx.settings, run, "run_fixture", held, "decision_fixture")
    assert result["status"] == "succeeded"
    assert len(calls) == 1 and calls[0]["approved_by"] == "decision_fixture"


def test_connected_action_resume_keeps_original_person(configured, monkeypatch):
    ctx, _, calls = configured
    run = {"status": "awaiting_approval", "project_id": "p", "finalize_ctx": {"agent_step": {
        "mcp_only": True, "requester": "usr_someone_else", "role_key": "helm"}}}
    monkeypatch.setattr(agent_loop, "load_agent_run", lambda *args: run)
    result = agent_loop.resume_agent_run(None, ctx.settings, "run_fixture")
    assert result["status"] == "denied" and not calls


def test_personal_connector_grant_is_scoped_and_pinned_on_resume(monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timezone
    from boss_engine.identity import delegation, grants, lineage, runs

    actor = lineage.Acting("usr_alice", "org_test")
    context = SimpleNamespace(is_human_session=True, principal=SimpleNamespace(id="usr_alice"), ambient=None)
    monkeypatch.setattr(lineage, "current", lambda: actor)
    monkeypatch.setattr(lineage, "current_context", lambda: context)
    monkeypatch.setattr(runs, "agent_for_role", lambda *a: "agt_helm")
    base = delegation.DelegationGrant(
        id="dlg_tickets", org_id=actor.org_id, user_principal_id=actor.principal_id,
        agent_ids=("agt_helm",), permissions=connection_credentials.CONNECTED_ACTION_SCOPE,
        project_ids=("project",), resources={"mcp": {"as_user": True, "servers": ["tickets"]}},
        allow_subdelegation=False, allowed_children=(), max_depth=1, status=delegation.GrantStatus.ACTIVE,
        created_at=datetime.now(timezone.utc), expires_at=None)
    rows = [base]
    monkeypatch.setattr(grants, "for_person", lambda *a, **kw: rows)
    step = {"mcp_only": True, "requester": "usr_alice", "role_key": "helm", "mcp_server_ids": ["tickets"]}
    select = connection_credentials.connected_action_grant
    assert connection_credentials.CONNECTED_ACTION_SCOPE == {"skill:invoke"}
    assert agent_loop._agent_tool_permission("search_connected_tools", mcp_map={}, repo_map={},
                                            skill_map={}, on_demand_loader=None) == "skill:invoke"
    assert select(None, "project", step).grant_id == base.id
    assert select(None, "other", step) is None
    assert select(None, "project", {**step, "mcp_server_ids": ["other"]}) is None
    assert select(None, "project", {**step, "requester": "usr_bob"}) is None
    assert select(None, "project", step, resume=True) is None
    step["account_grant_id"] = base.id
    assert select(None, "project", step, resume=True).grant_id == base.id
    rows[:] = [replace(base, status=delegation.GrantStatus.REVOKED), replace(base, id="dlg_new")]
    assert select(None, "project", step, resume=True) is None
    rows[:] = [replace(base, authority_kind="captain"), replace(base, task_run_id="pending:test"),
               replace(base, agent_ids=("agt_other",))]
    assert select(None, "project", step) is None
    rows[:] = [base]
    context.is_human_session = False
    assert select(None, "project", step) is None


def test_personal_signin_failure_does_not_hide_server_from_other_users():
    from datetime import datetime, timezone
    down = {"reachable": False, "last_checked_at": datetime.now(timezone.utc).isoformat()}
    assert mcp_registry.known_unreachable({**down, "last_error": "TimeoutError: server unavailable"})
    for reason in ["CredentialUnavailable: delegation required", "CredentialNeedsReauth: sign in"]:
        assert not mcp_registry.known_unreachable({**down, "last_error": reason})


def test_background_resume_needs_original_mint_and_live_grant(monkeypatch):
    from boss_engine.identity import grants, runs
    cred = connection_credentials
    monkeypatch.setattr(cred, "principal_from_context", lambda *a: cred.CredentialPrincipal())
    monkeypatch.setattr(runs, "agent_for_role", lambda *a: "agt_helm")
    grant = SimpleNamespace(user_principal_id="usr_a", org_id="org_a", task_run_id=None, authority_kind=None)
    monkeypatch.setattr(grants, "load", lambda *a, **kw: grant)
    live = [True]
    monkeypatch.setattr(grants, "covers", lambda *a, **kw: live[0])
    org = [None]
    class DB:
        engine = object()
        def execute(self, query, params):
            if "approved_by" in str(query):
                # ent/authz-fixes #1: the resume reads who approved the held write — its
                # requester here.
                assert params == {"d": "dec_a", "p": "p"}
                return SimpleNamespace(scalar=lambda: "usr_a")
            assert params == {"run": "run_ag:arun_test", "grant": "dlg_a", "person": "usr_a",
                              "project": "p", "instance": "agt_helm#run_ag:arun_test"}
            return SimpleNamespace(scalar=lambda: org[0])
    calls = []
    @contextmanager
    def mint(engine, **kw):
        assert kw["scope"] == cred.CONNECTED_ACTION_SCOPE
        calls.append(kw["acting"].grant_id)
        yield object()
    monkeypatch.setattr(runs, "delegated", mint)
    step = {"requester": "usr_a", "account_grant_id": "dlg_a", "role_key": "helm"}
    def permitted(worker=True):
        with cred.connected_resume(DB(), "p", "arun_test", step, worker=worker,
                                   decision_id="dec_a") as allowed:
            return allowed
    assert not permitted()
    org[0] = "org_a"
    assert not permitted(worker=False)
    assert permitted()
    live[0] = False
    assert not permitted()
    assert calls == ["dlg_a"]
