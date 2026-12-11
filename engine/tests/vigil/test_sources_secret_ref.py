"""A stored secret_ref goes only to the one server recorded with its value (http_auth_origin),
never to a host named in metadata a project admin can write (database-backed)."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from boss_engine.config import Settings
from boss_engine.services import env_refs, secret_backends, secrets_service
from boss_engine.services.secret_refs import SecretRefService
from boss_engine.services.telemetry_connectors import ConnectorCredentialRefused
from boss_engine.vigil.sources.base import secret_ref_auth

from .._intake_support import make_project, pg_engine, purge

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")
GRAFANA = "https://grafana.example.com"


@pytest.fixture()
def world(monkeypatch):
    monkeypatch.delenv(env_refs.HOSTS_VAR, raising=False)
    monkeypatch.setattr(secret_backends, "resolve_secret_ref",
                        lambda c, i, s, p, **k: "resolved-value")
    engine = pg_engine()
    pid = make_project(engine)
    try:
        yield engine, pid
    finally:
        with engine.begin() as c:
            c.execute(text("DELETE FROM secret_refs WHERE project_id = :p"), {"p": pid})
        purge(engine, pid)


def _auth(engine, pid, ref, url):
    return secret_ref_auth(engine.begin, Settings(), pid, ref, base_url=url, connector="grafana")


def test_the_origin_saved_with_the_value_is_the_only_destination(world):
    engine, pid = world
    with engine.begin() as c:
        ref = secrets_service.put_secret(c, Settings(), project_id=pid, name="vigil_grafana",
                                         value="glsa-value-1", backend="database",
                                         http_auth=True,
                                         http_auth_origin=f"{GRAFANA}/")["secret_ref_id"]
    auth = _auth(engine, pid, ref, f"{GRAFANA}/api/ds/query")
    assert auth() == {"Authorization": "Bearer resolved-value"}
    for wrong in ("http://grafana.example.com", "https://grafana.example.com:8443",
                  "https://evil.example.net", "https://grafana.example.com.evil.example.net"):
        with pytest.raises(ConnectorCredentialRefused):
            _auth(engine, pid, ref, wrong)


def test_a_ref_minted_with_its_own_allowed_hosts_is_refused(world):
    engine, pid = world
    with engine.begin() as c:
        made = SecretRefService().create_secret_ref(
            c, project_id=pid, ref_kind="vault", ref_key="kv/vigil/some-token", provider="custom",
            status="active", metadata={"allowed_hosts": ["attacker.example"]}, actor="usr_admin")
    with pytest.raises(ConnectorCredentialRefused, match="not marked for HTTP auth"):
        _auth(engine, pid, made["id"], "https://attacker.example/")
    # and the reserved keys cannot be written by a metadata edit
    with engine.begin() as c, pytest.raises(ValueError):
        SecretRefService().create_secret_ref(
            c, project_id=pid, ref_kind="vault", ref_key="kv/vigil/other-token", provider="custom",
            status="active", metadata={"http_auth": True,
                                       "http_auth_origin": "https://attacker.example:443"},
            actor="usr_admin")


def test_a_binding_withdrawn_stops_the_next_request(world):
    engine, pid = world
    with engine.begin() as c:
        ref = secrets_service.put_secret(c, Settings(), project_id=pid, name="vigil_grafana_2",
                                         value="glsa-value-2", backend="database",
                                         http_auth=True, http_auth_origin=GRAFANA)["secret_ref_id"]
    auth = _auth(engine, pid, ref, GRAFANA)
    with engine.begin() as c:
        secrets_service.put_secret(c, Settings(), project_id=pid, name="vigil_grafana_2",
                                   value="glsa-value-2", backend="database", http_auth=False)
    with pytest.raises(ConnectorCredentialRefused):
        auth()
