"""Security audit C-03, the upgrade: the SSRF guard must not silently cut off a working server.

A server registered before the guard on a loopback/LAN address — the operator's Grafana MCP at
http://host.docker.internal:8001/mcp, a personal bridge on 127.0.0.1 — is allowed ONCE at the first
boot with the guard, with an audit event, and Skills & MCP says how many. A private server added
AFTER the upgrade is refused until a person allows it ("Allow this private address"), and a cloud
metadata address is never allowed by anything.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import mcp_registry, outbound_guard
from boss_engine.services.mcp_client import MCPCallFailed, MCPClient, allowing

PROJECT = "boss-dogfood"
ADDRESSES = {"host.docker.internal": ["192.168.65.254"], "new-lan.example.com": ["10.0.0.9"],
             "public.example.com": ["93.184.216.34"]}


@pytest.fixture(autouse=True)
def _world(monkeypatch, engine):
    monkeypatch.setattr(outbound_guard, "TEST_LOOPBACK_ALLOWED", False)
    monkeypatch.setattr(outbound_guard, "_resolve",
                        lambda host, port: ADDRESSES.get(host) or (_ for _ in ()).throw(OSError(host)))
    monkeypatch.delenv("BOSS_MCP_URL_ALLOWLIST", raising=False)
    from boss_engine.config import get_settings

    monkeypatch.setattr(get_settings(), "outbound_allow_private", "")
    with engine.begin() as c:
        c.execute(text("DELETE FROM system_state WHERE key = :k"), {"k": mcp_registry.UPGRADE_KEY})
    yield
    with engine.begin() as c:
        c.execute(text("DELETE FROM system_state WHERE key = :k"), {"k": mcp_registry.UPGRADE_KEY})


def _existing(engine, url: str) -> str:
    """A server as an older release stored it: no allowance column set."""
    sid = f"mcp_{uuid.uuid4().hex[:10]}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO mcp_servers (id, project_id, name, url, transport, enabled) "
                       "VALUES (:id, :p, :n, :u, 'http', true)"),
                  {"id": sid, "p": PROJECT, "n": f"old-{sid}", "u": url})
    return sid


def _guard(engine, url: str, server_id: str | None = None) -> None:
    """The guard as a call to ``server_id`` sees it: the org's patterns + THAT server's allowance."""
    with engine.begin() as c:
        patterns = mcp_registry.mcp_allow_patterns(c, PROJECT, server_id=server_id)
    allowing(MCPClient(object()), patterns)._guard(url)  # type: ignore[arg-type]


def _events(engine, kind: str, server_id: str) -> list[dict]:
    with engine.begin() as c:
        return [dict(r) for r in c.execute(text(
            "SELECT actor, data FROM events WHERE event_type = :k AND entity_id = :id"),
            {"k": kind, "id": server_id}).mappings()]


def test_an_existing_private_server_still_works_after_the_upgrade(engine, client):
    grafana = _existing(engine, "http://host.docker.internal:8001/mcp")
    metadata = _existing(engine, "http://169.254.169.254/latest/meta-data/")
    public = _existing(engine, "https://public.example.com/mcp")

    done = mcp_registry.allow_existing_private_servers(engine)
    assert done["ran_now"] is True
    allowed = {a["server_id"]: a["destination"] for a in done["allowed"]}
    assert allowed.get(grafana) == "http://host.docker.internal:8001"
    assert public not in allowed and metadata not in allowed
    assert metadata in {r["server_id"] for r in done["refused_metadata"]}

    _guard(engine, "http://host.docker.internal:8001/mcp", grafana)      # still reachable
    with pytest.raises(MCPCallFailed):
        _guard(engine, "http://host.docker.internal:5432/", grafana)     # not another port
    with pytest.raises(MCPCallFailed, match="metadata"):
        _guard(engine, "http://169.254.169.254/latest/meta-data/", metadata)

    with engine.begin() as c:
        audited = c.execute(text(
            "SELECT count(*) FROM events WHERE event_type = 'mcp.private_destination_allowed' "
            "AND entity_id = :id AND actor = 'boss-upgrade'"), {"id": grafana}).scalar()
    assert audited == 1

    # Skills & MCP says so.
    listed = client.get("/v1/mcp/servers", params={"project_id": PROJECT})
    assert listed.status_code == 200, listed.text
    notice = listed.json()["private_allowed_on_upgrade"]
    assert notice and notice["count"] >= 1
    assert grafana in {s["server_id"] for s in notice["servers"]}
    row = next(i for i in listed.json()["items"] if i["id"] == grafana)
    assert row["private_destination"] == "http://host.docker.internal:8001"


def test_it_runs_once_so_a_server_added_later_is_not_allowed_by_it(engine):
    mcp_registry.allow_existing_private_servers(engine)
    later = _existing(engine, "http://new-lan.example.com:9000/mcp")
    again = mcp_registry.allow_existing_private_servers(engine)
    assert again["ran_now"] is False
    with engine.begin() as c:
        assert mcp_registry.private_destination_of(c, PROJECT, later) is None
    with pytest.raises(MCPCallFailed):
        _guard(engine, "http://new-lan.example.com:9000/mcp", later)


def test_a_new_private_server_is_refused_until_a_person_allows_it(engine, client):
    mcp_registry.allow_existing_private_servers(engine)
    url = "http://new-lan.example.com:9100/mcp"
    tested = client.post("/v1/mcp/servers/test",
                         json={"project_id": PROJECT, "actor": "ceo", "url": url})
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is False
    assert tested.json()["private_address"] is True           # the sheet offers "Allow…"

    name = f"lan-{uuid.uuid4().hex[:6]}"
    plain = client.post("/v1/mcp/servers", json={"project_id": PROJECT, "actor": "ceo",
                                                 "name": name, "url": url})
    assert plain.status_code == 201, plain.text
    with pytest.raises(MCPCallFailed):
        _guard(engine, url, plain.json()["id"])

    allowed = client.post("/v1/mcp/servers", json={"project_id": PROJECT, "actor": "ceo",
                                                   "name": name + "-ok", "url": url,
                                                   "allow_private_address": True})
    assert allowed.status_code == 201, allowed.text
    _guard(engine, url, allowed.json()["id"])
    # The allowance is that server's: the first one, at the same address, is still refused.
    with pytest.raises(MCPCallFailed):
        _guard(engine, url, plain.json()["id"])
    with engine.begin() as c:
        assert c.execute(text(
            "SELECT count(*) FROM events WHERE event_type = 'mcp.private_destination_allowed' "
            "AND entity_id = :id"), {"id": allowed.json()["id"]}).scalar() == 1


def test_no_one_can_allow_a_metadata_address(client):
    r = client.post("/v1/mcp/servers", json={
        "project_id": PROJECT, "actor": "ceo", "name": f"meta-{uuid.uuid4().hex[:6]}",
        "url": "http://169.254.169.254/latest/", "allow_private_address": True})
    assert r.status_code == 422, r.text
    assert "metadata" in r.text


def test_an_allowance_belongs_to_one_server_not_its_project(engine):
    """A second server in the same project at the allowed address stays refused."""
    first = _existing(engine, "http://host.docker.internal:8001/mcp")
    mcp_registry.allow_existing_private_servers(engine)
    second = _existing(engine, "http://host.docker.internal:8001/mcp")
    _guard(engine, "http://host.docker.internal:8001/mcp", first)
    with pytest.raises(MCPCallFailed):
        _guard(engine, "http://host.docker.internal:8001/mcp", second)
    with pytest.raises(MCPCallFailed):
        _guard(engine, "http://host.docker.internal:8001/mcp")        # no server named


def _allowed_one(engine) -> str:
    sid = _existing(engine, "http://host.docker.internal:8001/mcp")
    with engine.begin() as c:
        mcp_registry.allow_private_destination(c, PROJECT, sid, "http://host.docker.internal:8001/mcp",
                                               actor="ceo", reason="test")
    return sid


def _cleared(engine, sid: str, old: str = "http://host.docker.internal:8001") -> None:
    with engine.begin() as c:
        assert mcp_registry.private_destination_of(c, PROJECT, sid) is None
    events = _events(engine, "mcp.private_destination_cleared", sid)
    assert len(events) == 1 and events[0]["data"]["old_destination"] == old


def test_re_pointing_a_server_clears_its_allowance_and_says_so(engine):
    sid = _allowed_one(engine)
    with engine.begin() as c:
        mcp_registry.update_mcp_server(c, PROJECT, sid, actor="ceo",
                                       url="http://new-lan.example.com:9000/mcp")
    _cleared(engine, sid)
    with pytest.raises(MCPCallFailed):
        _guard(engine, "http://new-lan.example.com:9000/mcp", sid)


def test_the_same_address_keeps_its_allowance(engine):
    sid = _allowed_one(engine)
    with engine.begin() as c:
        mcp_registry.update_mcp_server(c, PROJECT, sid, actor="ceo",
                                       url="http://host.docker.internal:8001/other-path")
        assert mcp_registry.private_destination_of(c, PROJECT, sid) == "http://host.docker.internal:8001"
    assert _events(engine, "mcp.private_destination_cleared", sid) == []


def test_a_seed_migration_that_moves_a_server_clears_its_allowance(engine):
    sid = _allowed_one(engine)
    with engine.begin() as c:
        mcp_registry.migrate_seeded_server(c, PROJECT, sid, url="http://new-lan.example.com:9001/mcp",
                                           risk_tier=1, description=None, provenance={})
    _cleared(engine, sid)


def test_an_import_or_reseed_that_moves_a_server_clears_its_allowance(engine):
    sid = _allowed_one(engine)
    with engine.begin() as c:
        name = c.execute(text("SELECT name FROM mcp_servers WHERE id = :id"), {"id": sid}).scalar()
        mcp_registry.ensure_mcp_server(c, PROJECT, name, "http://new-lan.example.com:9002/mcp")
    _cleared(engine, sid)


def test_a_server_disabled_at_upgrade_is_allowed_by_a_person_not_by_the_upgrade(engine, client):
    sid = _existing(engine, "http://host.docker.internal:8001/mcp")
    with engine.begin() as c:
        c.execute(text("UPDATE mcp_servers SET enabled = false WHERE id = :id"), {"id": sid})
    done = mcp_registry.allow_existing_private_servers(engine)
    assert sid not in {a["server_id"] for a in done["allowed"]}
    with engine.begin() as c:
        c.execute(text("UPDATE mcp_servers SET enabled = true WHERE id = :id"), {"id": sid})
    with pytest.raises(MCPCallFailed):
        _guard(engine, "http://host.docker.internal:8001/mcp", sid)
    r = client.patch(f"/v1/mcp/servers/{sid}", params={"project_id": PROJECT},
                     json={"allow_private_address": True})
    assert r.status_code == 200, r.text
    assert r.json()["private_destination"] == "http://host.docker.internal:8001"
    _guard(engine, "http://host.docker.internal:8001/mcp", sid)
    assert len(_events(engine, "mcp.private_destination_allowed", sid)) == 1


def test_the_anonymous_endpoint_check_goes_through_the_guard(engine, monkeypatch):
    """#586's endpoint check (check=endpoint) is an outbound call too: metadata never reaches it,
    a private address is refused unless THAT server is allowed, and an allowed private server is
    probed the signed way with its own allowance (the anonymous check is public-only)."""
    from boss_engine.config import get_settings
    from boss_engine.db import begin
    from boss_engine.services import mcp_oauth

    checked: list[str] = []
    monkeypatch.setattr(mcp_oauth, "endpoint_check",
                        lambda url: checked.append(url) or {"ok": True, "message": "ok"})
    probed: dict[str, list] = {}

    def fake_probe(_settings, url, **kw):
        probed[url] = list(kw.get("allow_patterns") or [])
        return {"reachable": True, "tools": [], "error": None}

    monkeypatch.setattr(mcp_registry, "probe", fake_probe)
    meta = _existing(engine, "https://169.254.169.254/mcp")
    lan = _existing(engine, "https://new-lan.example.com:8443/mcp")
    allowed_lan = _existing(engine, "https://new-lan.example.com:8444/mcp")
    public = _existing(engine, "https://public.example.com/mcp")
    with engine.begin() as c:
        mcp_registry.allow_private_destination(c, PROJECT, allowed_lan,
                                               "https://new-lan.example.com:8444/mcp",
                                               actor="ceo", reason="test")
    items = mcp_registry.servers_with_tools(lambda: begin(engine), get_settings(), PROJECT,
                                            max_age_seconds=0, test_endpoint=True)
    by_id = {i["id"]: i for i in items}
    assert "metadata" in by_id[meta]["endpoint_check"]["message"]
    assert by_id[lan]["endpoint_check"]["ok"] is False
    assert "endpoint_check" not in by_id[allowed_lan]
    assert probed["https://new-lan.example.com:8444/mcp"] == ["https://new-lan.example.com:8444"]
    assert "https://public.example.com/mcp" in checked
    assert not any("169.254" in u or "new-lan" in u for u in checked)
