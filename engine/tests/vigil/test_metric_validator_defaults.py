"""Legacy installed metric profiles still supply the two tool names on current BOSS."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from boss_engine.vigil import sources_config
from boss_engine.vigil.sources import governed_mcp


def test_installed_profile_tool_pair_and_explicit_overrides(monkeypatch):
    pair = ("get_dashboard", "query_panel")
    monkeypatch.setattr(governed_mcp, "profile_for", lambda name, options: SimpleNamespace(validator_tools=pair))
    config = {"profile": "installed", "server_id": "metrics"}
    def check(**overrides):
        return sources_config.check_config(Mock(), "org", "mcp", {**config, **overrides})

    assert (check()["dashboard_tool"], check()["query_tool"]) == pair
    assert check(dashboard_tool="read_board", query_tool="read_range")["query_tool"] == "read_range"
    with pytest.raises(sources_config.SourceConfigError):
        check(dashboard_tool="read_board")


@pytest.mark.parametrize("policy,kind,available", [
    ("shared", "none", True), ("shared", "oauth", False),
    ("per_user_fallback", "bearer", True), ("per_user", "none", False),
])
def test_task_preflight_uses_the_source_account_policy(monkeypatch, policy, kind, available):
    from boss_engine.services import connection_credentials as creds, mcp_registry
    from boss_engine.vigil import access

    monkeypatch.setattr(mcp_registry, "get_mcp_server", lambda *args: {
        "enabled": True, "credential_policy": policy, "auth": {"type": kind}})
    monkeypatch.setattr(creds, "find", lambda *args, **kw: None)
    monkeypatch.setattr(creds, "org_of_project", lambda *args: "org")
    assert access._has_credential(Mock(), "ops", "metrics", "person") is available
