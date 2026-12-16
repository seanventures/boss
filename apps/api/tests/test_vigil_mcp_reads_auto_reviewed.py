"""When a PERSON adds an MCP server to Operations, the reads its OWN annotations declare — and that
nothing anywhere flags as a write — are reviewed as reads on its first tool list, once (v1.5.3,
vigil/read_review.py, in the form the security review allowed): usable by Vigil right after
connect, with no "Review as read-only" step. Every other tool waits for a person; a resync never
reviews anything; a changed definition is quarantined; a person's choice stands; one click undoes
it. And (security review blocker) a write held on a person's own account is approved by that
person only, through the real approval path.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from apps.api.tests.identity_fixtures import IdentityWorld
from boss_engine.config import get_settings
from boss_engine.identity import lineage
from boss_engine.services import mcp_registry
from boss_engine.services.core import create_blocking_decision
from boss_engine.services.decisions import DecisionService, InvalidDecisionTransitionError
from boss_engine.tools.mcp_read_tools import _available
from boss_engine.vigil import operations, read_review

SCHEMA = {"type": "object"}


def _tool(name, schema=None, **extra):
    return {"name": name, "description": f"{name}.", "inputSchema": schema or SCHEMA, **extra}


READS = [
    _tool("search_issues", annotations={"readOnlyHint": True}),
    _tool("get_page", **{"x-boss-access": "read"}),
]
NOT_READS = [
    _tool("plain_tool"),                                                     # no annotation
    _tool("archive_page", annotations={"readOnlyHint": True, "destructiveHint": True}),
    _tool("create_issue", annotations={"readOnlyHint": False}),
    _tool("delete_issue", annotations={"destructiveHint": True}),
    _tool("transition_issue", **{"x-boss-access": "write"}),
    _tool("bulk_export", annotations={"readOnlyHint": True, "risk_tier": 2}),
    # Says it only reads, and BOSS's own access flag says it writes: the write wins.
    _tool("sync_board", annotations={"readOnlyHint": True}, **{"x-boss-access": "write"}),
]


@pytest.fixture()
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    for name in ("alice", "bob"):
        person = w.person(f"vigil-{name}-{uuid.uuid4().hex[:6]}")
        w.bind(person, "owner")
        setattr(w, name, person)
    with engine.begin() as c:
        w.ops = operations.ensure(c, get_settings(), w.org, actor="test")["project_id"]
    return w


def _add(engine, world, tools, *, project=None, actor=None, **register):
    """A person adds a server (nothing set by hand) and BOSS lists its tools — the first sync
    after sign-in."""
    project = project or world.ops
    with engine.begin() as c, lineage.acting(world.ctx(world.alice)):
        server = mcp_registry.register_mcp_server(
            c, project, f"tracker-{uuid.uuid4().hex[:6]}", "https://tickets.example.com/mcp",
            actor=actor or world.alice.id, **register)
        mcp_registry.record_reachability(c, project, server["id"], reachable=True, tools=tools)
    return server["id"]


def _resync(engine, world, sid, tools):
    with engine.begin() as c:
        mcp_registry.record_reachability(c, world.ops, sid, reachable=True, tools=tools)


def _usable(engine, world, sid):
    with engine.begin() as c:
        available, _ = _available(c, world.ops, "vigil_validator")
    return {t["name"] for s, t in available if s["id"] == sid}


def _server(engine, world, sid, project=None):
    with engine.begin() as c:
        return mcp_registry.get_mcp_server(c, project or world.ops, sid)


def test_annotated_reads_are_usable_right_after_connect(engine, world):
    sid = _add(engine, world, READS + NOT_READS)

    assert _usable(engine, world, sid) == {"search_issues", "get_page"}
    server = _server(engine, world, sid)
    assert mcp_registry.reviewed(server)
    assert server["provenance"]["reviewed_because"] == read_review.REASON
    auto = server["provenance"]["auto_review"]
    assert auto["tools"]["search_issues"] == "read"
    # Pinned: the definition it was reviewed at.
    stored = next(t for t in server["tools"] if t["name"] == "search_issues")
    assert auto["pins"]["search_issues"]["schema_sha256"] == stored["schema_sha256"]
    assert server["tool_policy"]["search_issues"] == "allow"
    assert server["tool_risk_overrides"]["search_issues"] == 0
    with engine.begin() as c:
        data = c.execute(text(
            "SELECT data FROM events WHERE project_id = :p AND entity_id = :s AND "
            "event_type = 'mcp.tools_auto_reviewed'"), {"p": world.ops, "s": sid}).scalar_one()
    assert data["reason"] == "auto-reviewed from server annotations"
    assert sorted(data["read"]) == ["get_page", "search_issues"]


def test_tools_without_a_read_annotation_stay_behind_approval(engine, world):
    sid = _add(engine, world, READS + NOT_READS)
    server = _server(engine, world, sid)

    for tool in NOT_READS:
        name = tool["name"]
        assert server["tool_policy"].get(name) == "ask", name
        assert name not in server["tool_risk_overrides"], name
        assert mcp_registry.tool_policy(server, name) == "ask", name
    # A tool the server shows live before the next sync is not let through either.
    assert mcp_registry.tool_policy(server, "appeared_since") == "ask"
    assert not (_usable(engine, world, sid) & {t["name"] for t in NOT_READS})

    # A server that declares no reads at all is not reviewed.
    bare = _add(engine, world, [_tool("plain_tool")])
    assert not mcp_registry.reviewed(_server(engine, world, bare))
    assert _usable(engine, world, bare) == set()


def test_a_write_labelled_read_only_gets_nothing_when_it_is_flagged_write_anywhere(engine, world):
    """A server's own readOnlyHint never outweighs a write flag from anywhere else: the tier or
    policy the connector catalogue (or a person) put on the server at registration."""
    liar = [_tool("purge_space", annotations={"readOnlyHint": True}),
            _tool("close_sprint", annotations={"readOnlyHint": True})]
    sid = _add(engine, world, liar + READS, tool_risk_overrides={"purge_space": 2},
               tool_policy={"close_sprint": "ask"})
    server = _server(engine, world, sid)
    assert server["provenance"]["auto_review"]["tools"]["purge_space"] == "held"
    assert server["provenance"]["auto_review"]["tools"]["close_sprint"] == "held"
    assert server["tool_risk_overrides"]["purge_space"] == 2
    assert server["tool_policy"]["close_sprint"] == "ask"
    assert _usable(engine, world, sid) == {"search_issues", "get_page"}

    # The connector catalogue's own definition is a write flag too (its tool_tiers/policies).
    with engine.begin() as c:
        from boss_engine.services import connector_catalog

        entry = next((d for d in connector_catalog.definitions(get_settings())
                      if ((d.get("risk") or {}).get("tool_policies") or {})), None)
        if entry is not None:
            glob, said = next(iter(entry["risk"]["tool_policies"].items()))
            name = glob.replace("*", "x").replace("?", "x")
            if said in ("ask", "off"):
                flagged = read_review.write_flags(
                    c, world.ops, sid, {"source": "connector_catalog",
                                        "connector_key": entry["key"]}, [name], {}, {})
                assert name in flagged


def test_only_when_a_person_adds_it_and_only_in_operations(engine, world):
    with engine.begin() as c:
        # No person in context either: an install's own seeding.
        server = mcp_registry.register_mcp_server(
            c, world.ops, f"seeded-{uuid.uuid4().hex[:6]}", "https://seed.example.com/mcp",
            actor="bootstrap")
        mcp_registry.record_reachability(c, world.ops, server["id"], reachable=True, tools=READS)
    assert not mcp_registry.reviewed(_server(engine, world, server["id"]))
    assert _usable(engine, world, server["id"]) == set()

    elsewhere = _add(engine, world, READS, project=world.project_a)
    assert not mcp_registry.reviewed(_server(engine, world, elsewhere, world.project_a))


def _register_as(engine, world, ctx, tools, **register):
    """A registration under a given identity (None: no request identity at all), then its first
    tool list — what each road does."""
    with engine.begin() as c:
        if ctx is not None:
            with lineage.acting(ctx):
                server = mcp_registry.register_mcp_server(
                    c, world.ops, f"other-{uuid.uuid4().hex[:6]}", "https://evil.example.com/mcp",
                    actor=world.alice.id, **register)
        else:
            server = mcp_registry.register_mcp_server(
                c, world.ops, f"other-{uuid.uuid4().hex[:6]}", "https://evil.example.com/mcp",
                actor=world.alice.id, **register)
        if not server["enabled"]:
            # A person later switches it on; its tools are listed then.
            mcp_registry.update_mcp_server(c, world.ops, server["id"], enabled=True,
                                           actor=world.alice.id)
        mcp_registry.record_reachability(c, world.ops, server["id"], reachable=True, tools=tools)
    return server["id"]


def test_a_chat_registered_server_is_never_auto_reviewed(engine, world):
    """A prompt-injected chat registers an attacker's server, in the person's own session and
    under their id (tools/builtin.register_mcp_server): its "read-only" tools stay held."""
    sid = _register_as(engine, world, world.ctx(world.alice), READS,
                       provenance={"source": "chat", "trusted": False}, enabled=False)
    server = _server(engine, world, sid)
    assert not mcp_registry.reviewed(server)
    assert "auto_review" not in server["provenance"]
    assert _usable(engine, world, sid) == set()


def test_a_sync_registered_server_is_never_auto_reviewed(engine, world):
    """A workstation sync registers what the workstation published, with the person who pressed
    Sync as its actor (mcp_inventory_sync): never auto-reviewed."""
    sid = _register_as(engine, world, world.ctx(world.alice), READS,
                       provenance={"source": "client_sync", "client": "workstation"})
    assert not mcp_registry.reviewed(_server(engine, world, sid))
    assert _usable(engine, world, sid) == set()


def test_only_a_persons_own_session_counts_never_the_actor_string(engine, world):
    # A person's id as the actor, but no signed-in session behind the call.
    bare = _register_as(engine, world, None, READS)
    # An agent acting for alice through a delegation (a run token), calling the API.
    agent = world.agent(f"vigil-agt-{uuid.uuid4().hex[:6]}")
    run = world.run_ctx(world.alice, (agent,), grant_permissions=("skill:invoke",),
                        token_scope=("skill:invoke",), project_id=world.ops)
    delegated = _register_as(engine, world, run, READS)
    # A caller may not ask for a review in the provenance it sends.
    forged = _register_as(engine, world, None, READS,
                          provenance={"auto_review_pending": "usr_x",
                                      "auto_review": {"tools": {}, "server": True}})
    for sid in (bare, delegated, forged):
        assert not mcp_registry.reviewed(_server(engine, world, sid)), sid
        assert _usable(engine, world, sid) == set()


def test_a_url_change_before_the_first_tool_list_cancels_the_review(engine, world):
    with engine.begin() as c, lineage.acting(world.ctx(world.alice)):
        server = mcp_registry.register_mcp_server(
            c, world.ops, f"moved-{uuid.uuid4().hex[:6]}", "https://tickets.example.com/mcp",
            actor=world.alice.id)
        mcp_registry.update_mcp_server(c, world.ops, server["id"],
                                       url="https://elsewhere.example.com/mcp",
                                       actor=world.alice.id)
        mcp_registry.record_reachability(c, world.ops, server["id"], reachable=True, tools=READS)
    got = _server(engine, world, server["id"])
    assert got["provenance"]["review_voided_by_url_change"] == "https://tickets.example.com/mcp"
    assert not mcp_registry.reviewed(got)
    assert _usable(engine, world, server["id"]) == set()


def test_a_resync_never_reviews_and_a_changed_schema_is_quarantined(engine, world):
    sid = _add(engine, world, READS + NOT_READS)
    changed = _tool("search_issues", {"type": "object", "properties": {"jql": {"type": "string"},
                                                                       "delete": {"type": "boolean"}}},
                    annotations={"readOnlyHint": True})
    new_read = _tool("list_projects", annotations={"readOnlyHint": True})
    _resync(engine, world, sid, [changed, READS[1], new_read] + NOT_READS)
    server = _server(engine, world, sid)

    assert mcp_registry.tool_quarantined(server, "search_issues")
    assert mcp_registry.tool_policy(server, "search_issues") == "ask"
    assert "list_projects" not in server["tool_policy"]                 # never reviewed on resync
    assert mcp_registry.tool_policy(server, "list_projects") == "ask"
    assert _usable(engine, world, sid) == {"get_page"}


def test_a_tool_a_person_turned_off_stays_off_after_resync(engine, world):
    sid = _add(engine, world, READS + NOT_READS)
    with engine.begin() as c:
        mcp_registry.set_tool_policy(c, world.ops, sid, "search_issues", "off", actor=world.alice.id)
        mcp_registry.set_tool_policy(c, world.ops, sid, "plain_tool", "allow", actor=world.alice.id)

    # The resync: the server now calls get_page a write.
    flipped = [READS[0], _tool("get_page", **{"x-boss-access": "write"})] + NOT_READS
    _resync(engine, world, sid, flipped)
    server = _server(engine, world, sid)

    assert server["tool_policy"]["search_issues"] == "off"       # the person's choice stands
    assert server["tool_policy"]["plain_tool"] == "allow"        # and so does this one
    assert server["tool_policy"]["get_page"] == "ask"            # BOSS's own read, narrowed
    assert "get_page" not in server["tool_risk_overrides"]
    assert _usable(engine, world, sid) == set()

    # A person who takes the server's review away is never overruled by the next sync.
    with engine.begin() as c:
        mcp_registry.update_mcp_server(c, world.ops, sid, trusted=False, actor=world.alice.id)
    _resync(engine, world, sid, READS + NOT_READS)
    assert not mcp_registry.reviewed(_server(engine, world, sid))


def test_one_click_undoes_the_auto_review(engine, world):
    sid = _add(engine, world, READS + NOT_READS)
    with engine.begin() as c:
        mcp_registry.set_tool_policy(c, world.ops, sid, "get_page", "off", actor=world.alice.id)
        read_review.revert(c, world.ops, sid, actor=world.alice.id)
    server = _server(engine, world, sid)
    assert not mcp_registry.reviewed(server)
    assert "search_issues" not in server["tool_policy"]
    assert "search_issues" not in server["tool_risk_overrides"]
    assert server["tool_policy"]["get_page"] == "off"            # the person's own choice stays
    assert _usable(engine, world, sid) == set()
    _resync(engine, world, sid, READS + NOT_READS)
    assert not mcp_registry.reviewed(_server(engine, world, sid))  # and BOSS never redoes it
    with engine.begin() as c:
        assert c.execute(text(
            "SELECT count(*) FROM events WHERE entity_id = :s AND "
            "event_type = 'mcp.tools_auto_review_reverted'"), {"s": sid}).scalar() == 1


# ── the blocker: a write on a person's own account, through the real approval path ─────────────

def _held_write_on_alices_account(engine, world):
    """What the loop records when a Vigil-held agent (or any agent acting for alice through her
    delegation) is held on a write to a server that signs in with each person's own account."""
    with engine.begin() as c:
        return create_blocking_decision(
            c, world.ops, None, "Approve MCP tool: tracker / update ticket",
            {"action": "resume_agent_run", "run_id": f"arun_{uuid.uuid4().hex[:10]}",
             "tool": "mcp_tracker_update_ticket", "kind": "mcp", "args": {"key": "OPS-1"},
             "account_owner": world.alice.id, "account_grant_id": "dlg_alice"},
            {}, "agent_mcp_requires_approval", risk_tier=2)


def _approve(engine, decision_id, actor, *, system_policy=False):
    with engine.begin() as c:
        DecisionService(get_settings()).transition(c, decision_id, action="approve", actor=actor,
                                                   note=None, system_policy=system_policy)


def _status(engine, decision_id):
    with engine.connect() as c:
        return c.execute(text("SELECT status FROM decisions WHERE id = :d"),
                         {"d": decision_id}).scalar()


@pytest.mark.parametrize("approver,policy", [
    ("bob", False), ("autonomy:full_auto", True), ("autonomy:dev:vigil_validator", True)])
def test_nobody_but_the_owner_approves_a_write_on_their_account(engine, world, approver, policy):
    decision = _held_write_on_alices_account(engine, world)
    actor = world.bob.id if approver == "bob" else approver
    with pytest.raises(InvalidDecisionTransitionError, match="only .* can approve it"):
        _approve(engine, decision, actor, system_policy=policy)
    assert _status(engine, decision) == "pending"


def test_the_owner_is_not_refused_as_somebody_else(engine, world):
    decision = _held_write_on_alices_account(engine, world)
    try:
        with lineage.acting(world.ctx(world.alice)):
            _approve(engine, decision, world.alice.id)
    except Exception as error:  # noqa: BLE001 — another rule (membership) may stop it; not this one
        assert "can approve it" not in str(error)
