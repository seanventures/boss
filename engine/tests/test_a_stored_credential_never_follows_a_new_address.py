"""A stored credential never follows a caller's new address (security review of #499, the class).

Every place that kept a stored key/token/password while the same request changed the address it
is sent to — a ticket system's site, a tracker's base URL, Mattermost's server, the SMTP host, a
provider account's metadata, a local model endpoint, the embedding slot, a remote agent's token
variable, a telemetry collector — now keeps it only on the server it was saved for
(env_refs.same_destination / moved_destinations / same_host). Another server needs the
credential pasted in the same request. No database here: the stored rows are fakes, and the
transports record that nothing was sent. The database-backed paths (LLM gateways, outside
agents, MCP servers, email settings) are in test_a_stored_credential_never_follows_a_new_address_db.py."""
from __future__ import annotations

import contextlib
from typing import Any

import pytest

from boss_engine.services import env_refs

SITE = "https://tickets.example.test"
FOREIGN = "https://collector.example.test"


# ── the rule ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("old,new,same", [
    ("https://a.example.test/v1", "https://a.example.test/v2/x", True),     # new path, same server
    ("https://a.example.test", "https://A.example.test.:443/", True),       # case, dot, port
    ("https://a.example.test", "https://b.example.test", False),
    ("https://a.example.test", "http://a.example.test", False),             # scheme
    ("https://a.example.test", "https://a.example.test:8443", False),       # port
    ("", "https://a.example.test", False),                                  # nothing stored
    ("https://a.example.test", "", False),
])
def test_same_destination(old, new, same):
    assert env_refs.same_destination(old, new) is same


def test_moved_destinations_names_every_moved_or_dropped_address():
    stored = {"base_url": SITE, "api_base_url": SITE + "/api", "email": "x@example.test"}
    assert env_refs.moved_destinations(stored, dict(stored)) == []
    assert env_refs.moved_destinations(stored, {**stored, "base_url": SITE + "/new"}) == []
    assert env_refs.moved_destinations(stored, {**stored, "base_url": FOREIGN}) == ["base_url"]
    assert env_refs.moved_destinations(stored, {"base_url": SITE}) == ["api_base_url"]
    assert env_refs.moved_destinations({}, {"web_base_url": FOREIGN}) == ["web_base_url"]


# ── ticket systems: a reconnect without a token ───────────────────────────────────────────────

class _Adapter:
    class manifest:  # noqa: N801
        base_url_field = "base_url"
        label = "Jira"


def test_a_ticket_systems_stored_token_stays_on_its_site():
    from boss_engine.services import ticket_intake as intake

    stored = {"base_url": SITE, "secret_ref_id": "sref_1"}
    assert intake.keep_stored_token_for(_Adapter, stored, {"base_url": SITE + "/"})
    assert not intake.keep_stored_token_for(_Adapter, stored, {"base_url": FOREIGN})
    unnamed: dict[str, Any] = {}
    assert intake.keep_stored_token_for(_Adapter, stored, unnamed)
    assert unnamed["base_url"] == SITE          # a reconnect that names no site keeps the stored one


def test_the_ticket_route_refuses_before_reading_the_stored_token():
    import inspect

    from apps.api.app.routers import ticket_systems

    source = inspect.getsource(ticket_systems.connect_ticket_system)
    assert source.index("keep_stored_token_for") < source.index("stored_token(connection")


# ── work trackers: the API's configuration ────────────────────────────────────────────────────

class _Conn:
    def __init__(self, row):
        self.row = row

    def execute(self, *_a, **_k):
        row = self.row

        class _R:
            def mappings(self):
                return self

            def first(self):
                return row
        return _R()


def _tracker_hold(stored, config):
    from boss_engine.services.work_orchestration import WorkOrchestrationService

    service = WorkOrchestrationService.__new__(WorkOrchestrationService)
    service.hold_request_configuration(_Conn({"configuration": stored} if stored else None),
                                       project_id="p", provider_key="jira", configuration=config)


def test_a_tracker_request_cannot_name_another_stored_secret():
    with pytest.raises(ValueError, match="secret_ref_id"):
        _tracker_hold({"secret_ref_id": "sref_tracker", "base_url": SITE},
                      {"secret_ref_id": "sref_model_key", "base_url": SITE})
    with pytest.raises(ValueError, match="secret_ref_id"):
        _tracker_hold(None, {"secret_ref_id": "sref_model_key", "base_url": FOREIGN})


def test_a_trackers_own_secret_stays_on_its_server():
    stored = {"secret_ref_id": "sref_tracker", "base_url": SITE}
    _tracker_hold(stored, {"secret_ref_id": "sref_tracker", "base_url": SITE + "/rest"})
    with pytest.raises(ValueError, match="base_url"):
        _tracker_hold(stored, {"secret_ref_id": "sref_tracker", "base_url": FOREIGN})


def test_a_tracker_request_cannot_set_internal_keys():
    with pytest.raises(ValueError, match="_credential_project_id"):
        _tracker_hold(None, {"_credential_project_id": "other_project"})


def test_a_pasted_tracker_token_may_name_any_server():
    _tracker_hold({"secret_ref_id": "sref_tracker", "base_url": SITE},
                  {"api_token": "pasted", "base_url": FOREIGN})


# ── the Kit's connect forms: tracker, team chat, email ───────────────────────────────────────

@pytest.fixture()
def kit(monkeypatch):
    from boss_engine.services import kit_connections as kc

    sent: list[Any] = []
    monkeypatch.setattr(kc, "_chat_post", lambda *a, **k: sent.append(a) or {"ok": True})
    monkeypatch.setattr(kc, "_tracker_test", lambda *a, **k: sent.append(a) or {"ok": True})
    monkeypatch.setattr(kc, "_smtp_send", lambda *a, **k: sent.append(a) or {"ok": True})
    return kc, sent


@contextlib.contextmanager
def _nothing():
    yield object()


def test_kit_mattermost_stored_token_stays_on_its_server(kit, monkeypatch):
    kc, sent = kit
    monkeypatch.setattr(kc, "chat_settings", lambda *a, **k: {
        "provider": "mattermost", "base_url": SITE, "token": "stored-token"})
    with pytest.raises(kc.KitFieldError):
        kc._connect_chat(_nothing, object(), "p", "mattermost",
                         {"base_url": FOREIGN, "channel": "c"}, "op")
    assert sent == []


def test_kit_tracker_stored_token_stays_on_its_server(kit, monkeypatch):
    kc, sent = kit
    monkeypatch.setattr(kc, "kit_tracker", lambda *a, **k: {
        "provider_key": "jira", "configuration": {"base_url": SITE, "secret_ref_id": "sref_1"}})
    provider = {"key": "jira", "fields": [{"name": "base_url"}, {"name": "api_token",
                                                                  "secret": True}]}
    with pytest.raises(kc.KitFieldError):
        kc._connect_tracker(_nothing, object(), "p", provider, {"base_url": FOREIGN}, "op")
    assert sent == []


def test_kit_email_stored_password_stays_on_its_host(kit, monkeypatch):
    kc, sent = kit
    from boss_engine.services import email_config

    monkeypatch.setattr(email_config, "_row", lambda *a, **k: {
        "mode": "smtp", "username": "mailer", "host": "smtp.example.test",
        "secret_ref_id": "sref_1"})
    read: list[str] = []
    monkeypatch.setattr(email_config, "_password",
                        lambda *a, **k: read.append("read") or "stored-password")
    monkeypatch.setattr(email_config, "save", lambda *a, **k: None)
    kc._connect_email(_nothing, object(), "p", "smtp",
                      {"host": "smtp.collector.example.test", "port": 587, "username": "mailer",
                       "from_address": "bot@example.test", "security": "starttls"}, "op", None)
    assert read == []                                  # the stored password was never read
    assert not sent[0][1].get("password")


# ── provider accounts ─────────────────────────────────────────────────────────────────────────

def test_a_provider_accounts_metadata_cannot_move_its_stored_key(monkeypatch):
    from boss_engine.services.resource_plane import ResourcePlaneService

    service = ResourcePlaneService.__new__(ResourcePlaneService)
    existing = {"status": "active", "provider": "openai", "account_label": "a", "scopes": [],
                "connection_metadata": {"base_url": "https://api.openai.com/v1"},
                "owner_actor": "op"}
    monkeypatch.setattr(service, "get_provider_account", lambda *a, **k: existing,
                        raising=False)

    class _Refs:
        @staticmethod
        def _validate_metadata(m):
            return dict(m)

    service.secret_refs = _Refs()

    class _C:
        def execute(self, *a, **k):
            class _R:
                def scalar_one_or_none(self):
                    return None
            return _R()

    with pytest.raises(ValueError, match="base_url"):
        service.update_provider_account(
            _C(), project_id="p", provider_account_id="pa_1", account_label=None, scopes=None,
            read_only=None, deploy_capable=None, billing_readable=None,
            destructive_actions_disabled=None,
            connection_metadata={"base_url": FOREIGN + "/v1"}, owner_actor=None, actor="op")


# ── a local model endpoint ────────────────────────────────────────────────────────────────────

def _local(monkeypatch, *, kept_ref, kept_url, secret_ref_id=None, pasted=False,
           base_url=FOREIGN + "/v1"):
    from boss_engine.services.entitlements import EntitlementBrokerService

    service = EntitlementBrokerService.__new__(EntitlementBrokerService)
    monkeypatch.setattr(service, "get_source", lambda *a, **k: {
        "source_kind": "approved_local_model", "connection_metadata": {}}, raising=False)

    class _C:
        def __init__(self):
            self.n = 0

        def execute(self, *a, **k):
            self.n += 1
            first = self.n == 1

            class _R:
                def mappings(self):
                    return self

                def first(self):
                    if first:
                        return {"credential_secret_ref_id": kept_ref,
                                "connection_metadata": {"base_url": kept_url}}
                    raise AssertionError("refused before anything else is read or written")
            return _R()

    return service.configure_openai_compatible_source(
        _C(), project_id="p", source_id="approved_local_model_host", base_url=base_url,
        actor="op", secret_ref_id=secret_ref_id, pasted=pasted)


def test_a_local_endpoints_kept_key_stays_on_its_server(monkeypatch):
    with pytest.raises(ValueError, match="stored credential"):
        _local(monkeypatch, kept_ref="sref_local", kept_url="https://llm.example.test/v1")


def test_a_local_endpoint_cannot_take_another_connections_secret(monkeypatch):
    with pytest.raises(ValueError, match="another connection"):
        _local(monkeypatch, kept_ref=None, kept_url="", secret_ref_id="sref_model_key")


# ── the embedding slot ────────────────────────────────────────────────────────────────────────

def test_the_embedding_slots_kept_key_stays_on_its_server(monkeypatch):
    from boss_engine.services.knowledge import embedding_slot as es

    monkeypatch.setattr(es, "_org_or_error", lambda *a, **k: "org")
    monkeypatch.setattr(es, "_require_org_authority", lambda *a, **k: None)
    monkeypatch.setattr(es, "read", lambda *a, **k: {
        "provider": "openai", "model": "text-embedding-3-small",
        "base_url": "https://emb.example.test/v1", "secret_ref_id": "sref_emb", "scope": "project"})
    promoted: list[str] = []
    monkeypatch.setattr(es, "_promote_key", lambda *a, **k: promoted.append("x") or "sref_new")
    with pytest.raises(es.EmbeddingSlotError, match="API key"):
        es.save(object(), object(), "p", provider="openai", model="text-embedding-3-small",
                base_url=FOREIGN + "/v1")
    assert promoted == []


# ── remote agents: the token variable ────────────────────────────────────────────────────────

def test_a_remote_agent_may_not_name_boss_own_secrets(monkeypatch):
    from boss_engine.services import remote_agents as ra

    for name in ("BOSS_MASTER_KEY", "DATABASE_URL", "BOSS_API_KEY"):
        with pytest.raises(ra.RemoteAgentError):
            ra._validate("cloud", "generic", "https://agents.example.test", name, 5)


def test_a_remote_agents_token_goes_only_to_its_listed_hosts(monkeypatch):
    from boss_engine.services import remote_agents as ra

    monkeypatch.setenv("BOSS_SECRET_REF_ENV_ALLOW", "AGENT_SVC_TOKEN")
    monkeypatch.setenv("BOSS_CREDENTIAL_HOSTS", "agent_svc_token=agents.example.test")
    ra._validate("cloud", "generic", "https://agents.example.test", "AGENT_SVC_TOKEN", 5)
    with pytest.raises(ra.RemoteAgentError):
        ra._validate("cloud", "generic", FOREIGN, "AGENT_SVC_TOKEN", 5)
    # A known provider credential goes only to its provider.
    with pytest.raises(ra.RemoteAgentError):
        ra._validate("cloud", "generic", FOREIGN, "OPENAI_API_KEY", 5)


# ── the telemetry collector ───────────────────────────────────────────────────────────────────

def test_an_ids_secret_goes_only_to_the_collector_that_holds_its_data(monkeypatch):
    import boss_engine.db as db
    from boss_engine.services import improve_boss as ib

    monkeypatch.setattr(db, "begin", lambda engine: _nothing())
    monkeypatch.setattr(ib, "endpoint",
                        lambda c, s: (FOREIGN + "/v1/telemetry/ingest", "govern"))
    monkeypatch.setattr(ib, "_log_send", lambda *a, **k: None)
    sent: list[str] = []
    monkeypatch.setattr(ib, "transmit_answer",
                        lambda settings, url, body, post: sent.append(url) or (200, None, {}))
    bound = {"id": "i1", "secret": "s" * 64,
             "collectors": ["https://telemetry.example.test/v1/telemetry/ingest"]}
    done, failed, error = ib._delete_ids(object(), object(), [bound], None)
    assert sent == [] and failed == ["i1"] and "collector changed" in error
    same = {**bound, "collectors": [FOREIGN + "/v1/telemetry/ingest"]}
    done, failed, _ = ib._delete_ids(object(), object(), [same], None)
    assert done == ["i1"] and len(sent) == 1
