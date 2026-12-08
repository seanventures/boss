"""A stored credential never follows a caller's new address — the database-backed paths.

LLM gateways (PATCH base_url kept the stored key), outside agents (any project secret could be
registered as the Bearer for an endpoint of the caller's choosing), MCP servers (a re-pointed
server's next tool listing carried the kept token) and the email settings (the kept SMTP
password went to a new host). Each now keeps the credential only on its stored server; another
server gets the credential pasted in the same request. The pure rule and the paths with no
database are in test_a_stored_credential_never_follows_a_new_address.py."""
from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.config import Settings

TEST_DB = os.environ.get("BOSS_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL", "")
SITE = "https://llm-gw.example.test"
FOREIGN = "https://collector.example.test"


@pytest.fixture(scope="module")
def eng():
    if not TEST_DB:
        pytest.skip("no test database")
    engine = create_engine(TEST_DB, future=True)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT 1 FROM llm_gateways, external_agents, mcp_servers LIMIT 1"))
    except Exception as error:  # pragma: no cover
        pytest.skip(f"test database unavailable or not migrated: {type(error).__name__}")
    return engine


@pytest.fixture()
def project(eng):
    pid = f"p_{uuid.uuid4().hex[:10]}"
    org = f"org_{pid}"
    with eng.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, :o) ON CONFLICT DO NOTHING"),
                  {"o": org})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, :w) "
                       "ON CONFLICT DO NOTHING"), {"w": f"ws_{pid}", "o": org})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                       "VALUES (:p, :w, :p, :p)"), {"p": pid, "w": f"ws_{pid}"})
    return pid


def _secret_ref(c, project: str, *, created_by: str = "op", age_minutes: int = 0,
                metadata: dict | None = None) -> str:
    ref = f"sref_{uuid.uuid4().hex[:16]}"
    c.execute(text(
        "INSERT INTO secret_refs (id, project_id, scope_type, scope_id, ref_kind, ref_key, "
        "secret_kind, storage_backend, status, created_by, metadata, created_at) "
        "VALUES (:id, :p, 'project', :p, 'database', :key, 'api_token', 'database', 'active', "
        ":by, CAST(:m AS JSONB), now() - make_interval(mins => :age))"),
        {"id": ref, "p": project, "key": f"keydest/{ref}", "by": created_by,
         "m": json.dumps(metadata or {}), "age": age_minutes})
    return ref


# ── LLM gateways ──────────────────────────────────────────────────────────────────────────────

class _Store:
    def __init__(self):
        self.held: dict[str, str] = {}

    def put(self, key, value):
        self.held[key] = value

    def get(self, key):
        return self.held[key]

    def delete(self, key):
        self.held.pop(key, None)


@pytest.fixture()
def gw(monkeypatch):
    from boss_engine.services import llm_gateway

    monkeypatch.setattr(llm_gateway, "_store", lambda settings: _Store())
    llm_gateway.reset_cache()
    yield llm_gateway
    llm_gateway.reset_cache()


def test_a_gateway_moved_to_another_server_needs_its_key_again(eng, project, gw):
    with eng.begin() as c:
        made = gw.create_gateway(c, Settings(), project, actor="op", name="LiteLLM",
                                 protocol="anthropic", base_url=SITE + "/v1",
                                 secret="gw-test-key-" + "g" * 30)
    with eng.begin() as c, pytest.raises(gw.GatewayError, match="key again"):
        gw.update_gateway(c, Settings(), project, made["id"], actor="op", base_url=FOREIGN)
    with eng.begin() as c:
        assert gw._owned(c, project, made["id"])["base_url"] == SITE   # unchanged
        moved = gw.update_gateway(c, Settings(), project, made["id"], actor="op",
                                  base_url=SITE + "/prefix")        # same server: kept
        assert moved["base_url"] == SITE + "/prefix"
        pasted = gw.update_gateway(c, Settings(), project, made["id"], actor="op",
                                   base_url=FOREIGN, secret="new-key-" + "n" * 30)
        assert pasted["base_url"] == FOREIGN


# ── outside agents ────────────────────────────────────────────────────────────────────────────

def _register(c, project, ref, *, url="https://agent.example.test/run", by="op"):
    from boss_engine.services.knowledge import external_agents

    return external_agents.register(c, project, display_name="Agent", endpoint_url=url,
                                    secret_ref=ref, sponsor_principal_id="person_1",
                                    created_by=by)


@pytest.fixture()
def resolvable(monkeypatch):
    from boss_engine.services.knowledge import external_agents

    monkeypatch.setattr(external_agents, "validate_endpoint", lambda url: None)


def test_an_outside_agent_claims_only_a_secret_written_for_it(eng, project, resolvable):
    from boss_engine.services.knowledge.external_agents import ExternalAgentError

    with eng.begin() as c:
        fresh = _secret_ref(c, project)
        agent = _register(c, project, fresh)
        bound = c.execute(text("SELECT metadata->>'bound_to' FROM secret_refs WHERE id = :i"),
                          {"i": fresh}).scalar()
        assert agent["secret_ref"] == fresh
        assert bound == "external_agent:https://agent.example.test:443"
        # The same agent server may be registered again with it.
        _register(c, project, fresh, url="https://agent.example.test/other")
    with eng.begin() as c, pytest.raises(ExternalAgentError, match="another destination"):
        _register(c, project, fresh, url=FOREIGN + "/run")


@pytest.mark.parametrize("why", ["old", "someone_else", "other_project"])
def test_an_outside_agent_cannot_take_another_stored_secret(eng, project, resolvable, why):
    from boss_engine.services.knowledge.external_agents import ExternalAgentError

    with eng.begin() as c:
        if why == "old":                 # e.g. a model key stored last week
            ref = _secret_ref(c, project, age_minutes=24 * 60)
        elif why == "someone_else":
            ref = _secret_ref(c, project, created_by="another-person")
        else:
            other = f"{project}_x"
            c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) "
                           "VALUES (:p, :w, :p, :p)"), {"p": other, "w": f"ws_{project}"})
            ref = _secret_ref(c, other)
    with eng.begin() as c, pytest.raises(ExternalAgentError):
        _register(c, project, ref)
    with eng.begin() as c:
        assert c.execute(text("SELECT count(*) FROM external_agents WHERE project_id = :p"),
                         {"p": project}).scalar() == 0


def _rewrite(c, ref, *, by="op", age_minutes=0):
    """The console re-saving the secret under the same name: put_secret's upsert keeps the row's
    created_at/created_by and records the write as the next version."""
    version = int(c.execute(text("SELECT COALESCE(MAX(version), 0) + 1 FROM secret_versions "
                                 "WHERE secret_ref_id = :i"), {"i": ref}).scalar())
    c.execute(text("INSERT INTO secret_versions (id, secret_ref_id, version, created_by, "
                   "created_at) VALUES (:id, :i, :v, :by, now() - make_interval(mins => :age))"),
              {"id": f"sver_{uuid.uuid4().hex[:12]}", "i": ref, "v": version, "by": by,
               "age": age_minutes})


def test_a_removed_agent_re_added_for_a_new_server_with_its_secret_retyped(eng, project,
                                                                          resolvable):
    """Remove, then add the same name for a new server: the console re-saves the secret under
    the same name (same reference). The value just retyped moves with it; an old value, one an
    active agent still sends to the old server, or one someone else wrote, does not."""
    from boss_engine.services.knowledge.external_agents import ExternalAgentError

    with eng.begin() as c:
        ref = _secret_ref(c, project, age_minutes=24 * 60,
                          metadata={"bound_to": "external_agent:https://agent.example.test:443"})
        _rewrite(c, ref, age_minutes=24 * 60)
    with eng.begin() as c:
        first = _register(c, project, ref)                         # same server: kept
    with pytest.raises(ExternalAgentError, match="another destination"), eng.begin() as c:
        _rewrite(c, ref)                                           # retyped, but in use
        _register(c, project, ref, url=FOREIGN + "/run")           # (rolled back)
    with eng.begin() as c:
        c.execute(text("UPDATE external_agents SET status = 'suspended' WHERE id = :i"),
                  {"i": first["id"]})
    with eng.begin() as c, pytest.raises(ExternalAgentError, match="another destination"):
        _register(c, project, ref, url=FOREIGN + "/run")           # not retyped: refused
    with eng.begin() as c:
        _rewrite(c, ref)                                           # retyped now: moves
        moved = _register(c, project, ref, url=FOREIGN + "/run")
        assert moved["secret_ref"] == ref
        assert c.execute(text("SELECT metadata->>'bound_to' FROM secret_refs WHERE id = :i"),
                         {"i": ref}).scalar() == "external_agent:https://collector.example.test:443"
        c.execute(text("UPDATE external_agents SET status = 'suspended' WHERE id = :i"),
                  {"i": moved["id"]})
    with pytest.raises(ExternalAgentError, match="another destination"), eng.begin() as c:
        _rewrite(c, ref, by="another-person")                      # someone else's write
        _register(c, project, ref, url="https://third.example.test/run")


def test_an_unbound_secret_of_an_older_install_is_claimed_once_retyped(eng, project, resolvable):
    from boss_engine.services.knowledge.external_agents import ExternalAgentError

    with eng.begin() as c:
        ref = _secret_ref(c, project, age_minutes=24 * 60)
    with eng.begin() as c, pytest.raises(ExternalAgentError, match="write this agent"):
        _register(c, project, ref)
    with eng.begin() as c:
        _rewrite(c, ref)
        assert _register(c, project, ref)["secret_ref"] == ref


# ── MCP servers ───────────────────────────────────────────────────────────────────────────────

def test_a_repointed_mcp_server_does_not_keep_its_token(eng, project):
    from boss_engine.services import mcp_registry

    with eng.begin() as c:
        server = mcp_registry.register_mcp_server(
            c, project, "tools", "https://mcp.example.test/mcp", actor="op")
        ref = _secret_ref(c, project)
        c.execute(text("UPDATE mcp_servers SET auth = CAST(:a AS JSONB) WHERE id = :i"),
                  {"a": json.dumps({"type": "bearer", "secret_ref_id": ref}), "i": server["id"]})
    with eng.begin() as c, pytest.raises(mcp_registry.McpServerError, match="token again"):
        mcp_registry.update_mcp_server(c, project, server["id"], actor="op",
                                       url=FOREIGN + "/mcp")
    with eng.begin() as c:
        assert mcp_registry.get_mcp_server(c, project, server["id"])["url"] == \
            "https://mcp.example.test/mcp"
        # The same server, another path: the token is kept.
        moved = mcp_registry.update_mcp_server(c, project, server["id"], actor="op",
                                               url="https://mcp.example.test/v2/mcp")
        assert moved["url"] == "https://mcp.example.test/v2/mcp"
        # Dropping the auth lets it move.
        mcp_registry.update_mcp_server(c, project, server["id"], actor="op",
                                       url=FOREIGN + "/mcp", auth={"type": "none"})


@pytest.mark.parametrize("held", ["secret_header", "sign_in"])
def test_a_repointed_mcp_server_does_not_carry_its_other_credentials(eng, project, held):
    """Secret header values (the headers policy) and people's stored sign-ins
    (connection_credentials) go with every call too: neither follows the server elsewhere."""
    from boss_engine.services import mcp_registry

    with eng.begin() as c:
        server = mcp_registry.register_mcp_server(
            c, project, "hdrs", "https://mcp.example.test/mcp", actor="op")
        ref = _secret_ref(c, project)
        if held == "secret_header":
            c.execute(text("UPDATE mcp_servers SET headers_policy = CAST(:h AS JSONB) "
                           "WHERE id = :i"),
                      {"h": json.dumps({"secret_headers": {"X-Api-Key": {"secret_ref_id": ref}}}),
                       "i": server["id"]})
        else:
            c.execute(text(
                "INSERT INTO connection_credentials (id, project_id, server_id, subject_kind, "
                "subject_id, vault_item_id, kind, created_by) VALUES (:id, :p, :s, 'user', "
                "'usr_x', :v, 'oauth', 'op')"),
                {"id": f"cc_{uuid.uuid4().hex[:12]}", "p": project, "s": server["id"],
                 "v": f"vi_{uuid.uuid4().hex[:12]}"})
    with eng.begin() as c, pytest.raises(mcp_registry.McpServerError, match="new MCP server"):
        mcp_registry.update_mcp_server(c, project, server["id"], actor="op",
                                       url=FOREIGN + "/mcp")
    with eng.begin() as c:
        moved = mcp_registry.update_mcp_server(c, project, server["id"], actor="op",
                                               url="https://mcp.example.test/v2/mcp")
        assert moved["url"] == "https://mcp.example.test/v2/mcp"


# ── email settings ────────────────────────────────────────────────────────────────────────────

def test_the_saved_smtp_password_stays_on_its_host(eng, project):
    from boss_engine.services import email_config

    with eng.begin() as c:
        email_config._write(c, project, {
            "shape": email_config.SHAPE, "mode": "smtp", "host": "smtp.example.test",
            "port": 587, "username": "mailer", "from_address": "bot@example.test",
            "use_tls": True, "use_ssl": False, "secret_ref_id": "sref_saved"}, "op")
    for host, user in (("smtp.collector.example.test", "mailer"),
                       ("smtp.example.test", "someone-else")):
        with eng.begin() as c, pytest.raises(email_config.EmailConfigError, match="password"):
            email_config.save(c, Settings(), project_id=project, host=host,
                              from_address="bot@example.test", actor="op", username=user)
    with eng.begin() as c:
        email_config.save(c, Settings(), project_id=project, host="SMTP.example.test",
                          from_address="bot@example.test", actor="op", username="mailer",
                          port=2525)
        assert email_config._row(c, project)["secret_ref_id"] == "sref_saved"
