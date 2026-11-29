from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from boss_engine.connectors.tickets import auth
from boss_engine.connectors.tickets.contract import AuthFailed, TicketConnection


def test_per_user_without_oauth_refuses_before_reading_shared_token(monkeypatch):
    shared = Mock(return_value="unused-test-credential")
    connection = TicketConnection("jira", {"credential_policy": "per_user"},
                                  credential_resolver=shared)
    monkeypatch.setattr(auth, "oauth_spec", lambda adapter: None)
    with pytest.raises(AuthFailed) as failure:
        auth.select_credential(connection, SimpleNamespace(display_name="Jira"))
    assert failure.value.reason == "needs_person_sign_in"
    shared.assert_not_called()


def test_missing_user_credential_never_falls_back(monkeypatch):
    from boss_engine.services import connection_credentials

    shared = Mock(return_value="unused-test-credential")
    connection = TicketConnection("jira", {"credential_policy": "per_user"},
                                  project_id="project-test", db=object(),
                                  person_id="usr_test", credential_resolver=shared)
    monkeypatch.setattr(auth, "oauth_spec", lambda adapter: {"per_user": True})
    monkeypatch.setattr(connection_credentials, "resolve",
                        lambda *args, **kwargs: SimpleNamespace(credential=None))
    with pytest.raises(AuthFailed) as failure:
        auth.select_credential(connection, SimpleNamespace(display_name="Jira"))
    assert failure.value.reason == "needs_person_sign_in"
    shared.assert_not_called()


def test_explicit_shared_policy_keeps_existing_behavior(monkeypatch):
    connection = TicketConnection("jira", {"credential_policy": "shared"},
                                  credential_resolver=lambda: "test-credential")
    monkeypatch.setattr(auth, "oauth_spec", lambda adapter: None)
    selected = auth.select_credential(connection, SimpleNamespace(display_name="Jira"))
    assert selected.subject_kind == "org"
