"""The enterprise MCP patch's security-review fixes (ent/authz-fixes), the unit half.

1. Only the requester approves a write on their own account (an mcp_only run with a personal
   delegation): refused at decision time and again on resume.
2. A connected action with no delegation is refused at once, in words.
4. A transient read's receipt keeps the sha256 and size of what was read.
5. tools/list pages are capped low and a broken later page keeps what was listed.
(The decision-time refusal through DecisionService.transition runs on a database:
test_ent_authz_fixes_db.py.)
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from boss_engine.services import connection_credentials as cc


class _Rows:
    """A connection answering the two reads these checks make: an agent run's finalize_ctx and
    a decision's approver."""

    def __init__(self, fctx, approved_by=None):
        self.fctx, self.approved_by = fctx, approved_by

    def execute(self, sql, params=None):
        text_ = str(sql)
        value = self.fctx if "finalize_ctx" in text_ else self.approved_by
        return SimpleNamespace(scalar=lambda: value)


ALICE_RUN = {"agent_step": {"mcp_only": True, "requester": "usr_alice",
                            "account_grant_id": "dlg_alice", "role_key": "pm"}}
CARD = {"recommendation": {"action": "resume_agent_run", "run_id": "arun_1", "tool": "mcp_x"}}


def test_bob_cannot_approve_a_write_on_alices_account():
    said = cc.own_account_refusal(_Rows(ALICE_RUN), CARD, "usr_bob")
    assert said and "only usr_alice can approve it" in said


def test_alice_approves_her_own_write():
    assert cc.own_account_refusal(_Rows(ALICE_RUN), CARD, "usr_alice") is None


def test_a_policy_never_approves_a_write_on_a_persons_account():
    assert cc.own_account_refusal(_Rows(ALICE_RUN), CARD, "usr_alice", system_policy=True)


def test_other_cards_are_untouched():
    shared = {"agent_step": {"mcp_only": True, "requester": "usr_alice", "role_key": "pm"}}
    assert cc.own_account_refusal(_Rows(shared), CARD, "usr_bob") is None      # no own account
    assert cc.own_account_refusal(_Rows(ALICE_RUN), {"recommendation": {
        "action": "review_pull_request", "run_id": "arun_1"}}, "usr_bob") is None


@pytest.mark.parametrize("approver,allowed", [("usr_bob", False), ("usr_alice", True)])
def test_resume_rechecks_who_approved(monkeypatch, approver, allowed):
    """On resume (the worker included) the write runs only if the requester approved it."""
    step = ALICE_RUN["agent_step"]
    monkeypatch.setattr(cc, "principal_from_context",
                        lambda *_a, **_k: SimpleNamespace(person_id=None))
    entered = []

    class Stop(Exception):
        pass

    def runs_agent_for_role(*_a, **_k):
        entered.append("past the approver check")
        raise Stop()

    monkeypatch.setattr("boss_engine.identity.runs.agent_for_role", runs_agent_for_role)
    scope = cc.connected_resume(_Rows(ALICE_RUN, approved_by=approver), "p", "arun_1", step,
                                worker=True, decision_id="dec_1")
    if allowed:
        with pytest.raises(Stop):
            with scope:
                pass
        assert entered
    else:
        with scope as ok:
            assert ok is False
        assert not entered


def test_a_connected_action_with_no_delegation_is_refused_at_once(monkeypatch):
    from boss_engine.services import agent_loop

    monkeypatch.setattr(cc, "connected_action_grant", lambda *_a, **_k: None)
    saved = []
    monkeypatch.setattr(agent_loop, "_save_run", lambda *a, **k: saved.append(a))
    monkeypatch.setattr(agent_loop, "_with_memory", lambda c, p, sp, *_a, **_k: sp)
    monkeypatch.setattr("boss_engine.services.ticket_intake.hold_writes_if_untrusted",
                        lambda c, f: f)
    with pytest.raises(cc.NoDelegation, match="My account › Agents for me"):
        agent_loop.run_agent_loop(None, SimpleNamespace(), "p", "sys", "Close OPS-1",
                                  finalize_ctx={"agent_step": {"mcp_only": True,
                                                               "requester": "usr_alice",
                                                               "role_key": "pm"}})
    assert saved == []                                     # no run was started


def test_a_transient_reads_receipt_proves_what_was_read():
    from boss_engine.services.mcp_registry import _transient_receipt

    output = {"series": [[1, 2.5], [2, 3.5]], "unit": "ms"}
    got = _transient_receipt(output)
    body = json.dumps(output, sort_keys=True, separators=(",", ":")).encode()
    assert got == {"transient_read": True, "sha256": hashlib.sha256(body).hexdigest(),
                   "bytes": len(body)}
    assert "series" not in got                               # never the samples themselves


class _Pages:
    def __init__(self, pages):
        self.pages, self.asked = list(pages), 0

    def __call__(self, url, method, params, headers):
        self.asked += 1
        return self.pages.pop(0) if self.pages else {"tools": [], "nextCursor": "again"}


def _client(pages):
    from boss_engine.services.mcp_client import MCPClient

    client = MCPClient.__new__(MCPClient)
    client._call = _Pages(pages)
    return client


def test_tools_list_pages_are_capped_low_and_keep_what_was_listed(caplog):
    from boss_engine.services import mcp_client

    assert mcp_client.MAX_TOOL_PAGES <= 20
    endless = [{"tools": [{"name": f"t{i}"}], "nextCursor": f"c{i}"} for i in range(50)]
    client = _client(endless)
    got = client.list_tools("http://mcp.invalid/mcp")
    assert len(got) == mcp_client.MAX_TOOL_PAGES and client._call.asked == mcp_client.MAX_TOOL_PAGES
    assert "still had more" in caplog.text


@pytest.mark.parametrize("bad", [{"tools": "nope"}, None, {"tools": [{"name": "x"}], "nextCursor": 7},
                                 {"tools": [{"name": "x"}], "nextCursor": "c0"}])
def test_a_broken_later_page_keeps_the_tools_listed(bad):
    first = {"tools": [{"name": "a"}, {"name": "b"}], "nextCursor": "c0"}
    got = _client([first, bad]).list_tools("http://mcp.invalid/mcp")
    assert [t["name"] for t in got][:2] == ["a", "b"]


def test_a_broken_first_page_is_still_an_error():
    from boss_engine.services.mcp_client import MCPError

    with pytest.raises(MCPError):
        _client([{"tools": "nope"}]).list_tools("http://mcp.invalid/mcp")
