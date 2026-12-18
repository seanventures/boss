"""Security audit C-02: API transport authentication is ON unless someone turns it off on purpose.

`require_api_auth` defaulted to False in code, `.env.example` shipped `BOSS_REQUIRE_API_AUTH=false`
and the Helm chart did not set it, so every deployment outside install.sh/compose let /v1 through
the transport check. Now the code, `.env.example`, compose and Helm all default it on; turning it
off is an explicit dev/test opt-out the API warns about at startup.

The second layer the audit asked about is confirmed here too: with the transport check OFF, the
per-route identity guard (BOSS_AUTHZ_MODE=enforce, the product default) still refuses an
unauthenticated caller on a @permit route.
"""
from __future__ import annotations

import pathlib

import pytest
import yaml
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[3]


def test_the_code_default_is_on():
    from boss_engine.config import Settings

    assert Settings.model_fields["require_api_auth"].default is True
    assert Settings.model_fields["authz_mode"].default == "enforce"


def test_the_example_env_turns_it_on():
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "BOSS_REQUIRE_API_AUTH=true" in lines
    assert "BOSS_REQUIRE_API_AUTH=false" not in lines


def test_compose_and_helm_turn_it_on():
    compose = (ROOT / "scripts/install/community-compose.yml").read_text()
    assert "BOSS_REQUIRE_API_AUTH: ${BOSS_REQUIRE_API_AUTH:-true}" in compose
    values = yaml.safe_load((ROOT / "deploy/helm/boss/values.yaml").read_text())
    assert values["api"]["requireApiAuth"] is True
    configmap = (ROOT / "deploy/helm/boss/templates/configmap.yaml").read_text()
    assert "BOSS_REQUIRE_API_AUTH:" in configmap and ".Values.api.requireApiAuth" in configmap


def test_turning_it_off_is_warned_about(monkeypatch):
    from apps.api.app import main

    monkeypatch.setattr(main.settings, "oidc_enabled", False)
    monkeypatch.setattr(main.settings, "enterprise_saml_enabled", False)
    monkeypatch.setattr(main.settings, "require_api_auth", False)
    warning = main.transport_auth_off_warning()
    assert warning and "BOSS_REQUIRE_API_AUTH=false" in warning and "OFF" in warning
    monkeypatch.setattr(main.settings, "require_api_auth", True)
    assert main.transport_auth_off_warning() is None


@pytest.fixture
def enforced(monkeypatch):
    from apps.api.app import main
    from boss_engine.config import get_settings

    def set_auth(required: bool) -> TestClient:
        for s in (main.settings, get_settings()):
            monkeypatch.setattr(s, "require_api_auth", required)
            monkeypatch.setattr(s, "authz_mode", "enforce")
            monkeypatch.setattr(s, "oidc_enabled", False)
            monkeypatch.setattr(s, "enterprise_saml_enabled", False)
            monkeypatch.setattr(s, "api_keys", "")
        return TestClient(main.app, raise_server_exceptions=False)

    return set_auth


@pytest.mark.parametrize("path", ["/v1/channels?project_id=boss-dogfood",
                                  "/v1/projects/boss-dogfood/preflight"])
def test_with_transport_auth_off_the_identity_guard_still_refuses_a_stranger(enforced, path):
    """The audit's 'second, per-route check', proven: no credential, transport check off,
    enforce mode → refused (401/403), never served."""
    client = enforced(False)
    r = client.get(path)
    assert r.status_code in (401, 403), (r.status_code, r.text[:300])


def test_with_transport_auth_on_a_stranger_is_refused_at_the_transport(enforced):
    client = enforced(True)
    r = client.get("/v1/channels?project_id=boss-dogfood")
    assert r.status_code in (401, 403, 503), (r.status_code, r.text[:300])


def test_the_charts_callers_carry_a_credential_and_the_notes_say_so():
    """With auth on, the chart's own caller of the API — the worker — must authenticate: it mints
    short-lived credentials from the mounted master key. The chart ships no console. NOTES and the
    README tell a Helm upgrader that /v1 now needs a credential."""
    values = yaml.safe_load((ROOT / "deploy/helm/boss/values.yaml").read_text())
    assert values["worker"]["ephemeralCredentials"] is True
    worker = (ROOT / "deploy/helm/boss/templates/worker-deployment.yaml").read_text()
    assert "BOSS_CONTROL_PLANE_URL" in worker and "masterKeyMountPath" in worker
    configmap = (ROOT / "deploy/helm/boss/templates/configmap.yaml").read_text()
    assert "BOSS_WORKER_EPHEMERAL_CREDENTIALS" in configmap and "BOSS_MASTER_KEY_FILE" in configmap
    templates = {p.name for p in (ROOT / "deploy/helm/boss/templates").iterdir()}
    assert not any("web" in n for n in templates), "a console in the chart would need a key too"
    notes = (ROOT / "deploy/helm/boss/templates/NOTES.txt").read_text()
    assert "API AUTHENTICATION IS" in notes and "requireApiAuth" in notes
    readme = (ROOT / "deploy/helm/boss/README.md").read_text()
    assert "API authentication is now ON for Helm installs" in readme
