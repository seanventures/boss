"""Credentials are referenced by vault ref ONLY (G12), enforced as a CLASS:

  * every secret field of every registered connector's schema refuses every raw-secret shape
    the repository redactor knows (one battery, run over the whole registry — a connector or a
    shape added later is covered with no change here);
  * a raw secret cannot be smuggled through a non-secret field, a nested mapping or a list;
  * the schema itself cannot dodge the rule: a secret-named field not declared secret, or a
    secret field with a default, is refused at registration;
  * a refusal never repeats the refused value.

The raw-secret test vectors are assembled at runtime (concatenation) so no secret-shaped
literal ever sits whole in this file.
"""
from __future__ import annotations

import pytest

from boss_engine.connectors.packs import (
    REGISTRY,
    ConfigField,
    ConnectorConfigError,
    ConnectorSpec,
    OperationSpec,
    RawSecretRefused,
    SpecError,
    create_connector,
    is_vault_ref,
    validate_config,
    validate_spec,
)
from boss_engine.connectors.packs.contract import VAULT_REF_KINDS, holds_raw_secret

from .support import CONFIGS, all_keys

KEYS = all_keys()

#: Raw secret material, one of every shape class the redactor masks. Assembled, never literal.
RAW_SECRETS = [
    "sk-" + "ant-api03-" + "Zq8xWv7uTs6rQp5oNm4l",                 # Anthropic-style key
    "sk-" + "proj-" + "Ab12Cd34Ef56Gh78Ij90",                      # OpenAI-style key
    "xox" + "b-2402-1180-" + "Zq8xWv7uTs6r",                       # Slack-style token
    "ghp_" + "Zq8xWv7uTs6rQp5oNm4lKj3iHg2f",                       # GitHub-style token
    "AKIA" + "ZQ8XWV7UTS6RQP5O",                                   # AWS-style access key
    "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiJ4In0" + "." + "Zq8xWv7uTs6r",   # a JWT
    "Bearer " + "abcdefghijklmnopqrstuvwxyz",                      # a pasted auth header
    "-----BEGIN PRIVATE KEY-----\n" + "MIIEvFixture\n" + "-----END PRIVATE KEY-----",
    "password=" + "hunter2!xyz",                                   # an inlined assignment
]

#: Accepted references: every one names WHERE a secret lives, never the secret.
VAULT_REFS = [
    "sr_abc123def",
    "vault:kv/pack/api-token",
    "env:PACK_API_TOKEN",
    "secret://northgate/tenants/x/api-key",
    "vault://kv/app#token",
    "${PACK_API_TOKEN}",
    "arn:aws:secretsmanager:us-east-1:000000000000:secret:pack-token",
]


def _secret_fields() -> list[tuple[str, str]]:
    found = [(spec.key, f.name)
             for spec in REGISTRY.specs() for f in spec.config_fields if f.secret]
    assert found, "at least one registered connector declares a secret config field"
    return found


@pytest.mark.parametrize("raw", RAW_SECRETS)
def test_every_secret_field_of_every_connector_refuses_every_raw_shape(raw):
    for key, field_name in _secret_fields():
        with pytest.raises(RawSecretRefused) as caught:
            create_connector(key, {field_name: raw})
        assert caught.value.path == field_name
        assert caught.value.connector == key


@pytest.mark.parametrize("ref", VAULT_REFS)
def test_every_secret_field_of_every_connector_accepts_a_vault_ref(ref):
    for key, field_name in _secret_fields():
        connector = create_connector(key, {field_name: ref})
        assert connector.config[field_name] == ref


@pytest.mark.parametrize("raw", RAW_SECRETS)
def test_a_raw_secret_cannot_be_smuggled_through_any_connector(raw, tmp_path):
    """Whatever field a connector offers: a raw secret nested anywhere in its config is
    refused, and a connector with no such field refuses the extra key outright."""
    for key in KEYS:
        spec = REGISTRY.get(key).spec
        open_fields = [f for f in spec.config_fields if not f.secret]
        factory = CONFIGS.get(key)
        base = dict(factory(tmp_path) if factory else {})
        if open_fields:
            config = dict(base)
            config[open_fields[0].name] = {"nested": {"inner": [raw]}}
            with pytest.raises(RawSecretRefused):
                create_connector(key, config)
        else:
            with pytest.raises(ConnectorConfigError):
                create_connector(key, {"anything": raw})


def test_a_credential_named_key_must_hold_a_reference_even_without_a_secret_shape():
    """The key side of the class: `token: <anything that is not a ref>` is refused wherever it
    nests, so an unknown provider's token (no recognisable shape) still cannot enter."""
    spec = REGISTRY.get("mock_rest").spec
    with pytest.raises(RawSecretRefused) as caught:
        validate_config(spec, {"endpoints": {"GET /x": {"status": 200,
                                                        "body": {"api_token": "opaque-value"}}}})
    assert "api_token" in caught.value.path
    # ... while the same key holding a vault ref passes: a reference is data, not a secret.
    validate_config(spec, {"endpoints": {"GET /x": {"status": 200,
                                                    "body": {"api_token": "env:PACK_TOKEN"}}}})


def test_a_schema_cannot_dodge_the_rule():
    base = dict(label="x", description="x", kind="mock", capabilities=("read",),
                operations=(OperationSpec("ping", "read"),))
    with pytest.raises(SpecError, match="secret-named"):
        validate_spec(ConnectorSpec(key="fake_dodger", **base,
                                    config_fields=(ConfigField("api_token"),)))
    with pytest.raises(SpecError, match="no default"):
        validate_spec(ConnectorSpec(key="fake_defaulter", **base,
                                    config_fields=(ConfigField("api_token_ref", secret=True,
                                                               default="vault:x"),)))
    with pytest.raises(SpecError, match="raw secret"):
        validate_spec(ConnectorSpec(
            key="fake_baker", **base,
            config_fields=(ConfigField("greeting", default=RAW_SECRETS[0]),)))


@pytest.mark.parametrize("raw", RAW_SECRETS)
def test_a_refusal_never_repeats_the_value(raw):
    key, field_name = _secret_fields()[0]
    with pytest.raises(RawSecretRefused) as caught:
        create_connector(key, {field_name: raw})
    assert raw not in str(caught.value)
    head = raw.splitlines()[0][:12]
    assert head not in str(caught.value)


def test_the_reference_grammar_accepts_refs_and_rejects_values():
    for ref in VAULT_REFS:
        assert is_vault_ref(ref), ref
        assert not holds_raw_secret(ref), ref
    for raw in RAW_SECRETS:
        assert not is_vault_ref(raw), raw
    assert not is_vault_ref("env:lowercase_is_a_value")
    assert not is_vault_ref("")
    assert not is_vault_ref(None)
    assert not is_vault_ref(42)


def test_vault_ref_kinds_mirror_the_secret_ref_service():
    """contract.VAULT_REF_KINDS is a mirror of SecretRefService.ALLOWED_REF_KINDS (not an
    import: that module needs sqlalchemy). This test holds the two equal so a kind added to
    the service is added to the contract in the same change."""
    from boss_engine.services.secret_refs import SecretRefService

    assert VAULT_REF_KINDS == frozenset(SecretRefService.ALLOWED_REF_KINDS)
