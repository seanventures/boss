"""A SECRET REFERENCE IS NOT A SECRET (laptop chain, wfr_b48aba1f, 2026-12-01).

The partner's corrected tenant file named where its key lives,
`api_key_ref: "secret://northgate/tenants/lumen-pay/api-key"`, and BOSS committed it as
`api_key_ref: "secret:[SECRET]"`: both maskers read the URI scheme `secret:` as a
`secret: <value>` pair. Every masker keeps a reference to a secret store intact, and still masks
a real inlined value.
"""
from __future__ import annotations

import pytest

from boss_engine.identity import redaction as identity_redaction
from boss_engine.services import redaction as services_redaction
from boss_engine.services import start_from_file, validators

MASKERS = {
    "identity.redact_text": identity_redaction.redact_text,
    "services.redact_secrets": services_redaction.redact_secrets,
    "services.mask_display": services_redaction.mask_display,
    "validators.mask": validators.mask,
    # the upload as the run stores and commits it ("Original file as given")
    "start_from_file.masked": start_from_file.masked,
}

REFERENCES = [
    'api_key_ref: "secret://northgate/tenants/lumen-pay/api-key"',
    "api_key: vault://kv/northgate#api-key",
    "token: arn:aws:secretsmanager:us-east-1:123456789012:secret:northgate-AbCdEf",
    "password: ${DB_PASSWORD}",
    'secret: "gcp-secret://projects/p/secrets/api/versions/latest"',
    "client_secret: env:NORTHGATE_CLIENT_SECRET",
    "secret_key: https://northgate.vault.azure.net/secrets/api-key",
]


@pytest.mark.parametrize("name", sorted(MASKERS))
@pytest.mark.parametrize("line", REFERENCES)
def test_a_reference_survives_every_masker(name, line):
    assert MASKERS[name](line + "\n") == line + "\n"


@pytest.mark.parametrize("name", sorted(MASKERS))
def test_the_laptop_file_keeps_its_reference_and_loses_its_inlined_key(name):
    text = ('      api_key_ref: "secret://northgate/tenants/lumen-pay/api-key"\n'
            '      api_key: "demo-not-a-real-key-0000"\n')
    out = MASKERS[name](text)
    assert 'api_key_ref: "secret://northgate/tenants/lumen-pay/api-key"' in out
    assert "demo-not-a-real-key-0000" not in out


@pytest.mark.parametrize("name", sorted(MASKERS))
def test_a_real_secret_is_still_masked(name):
    for line in ('password: "Sup3rSecretValue99"', "api_key=demo-not-a-real-key-0000",
                 "DATABASE_URL=postgres://app:pw12345678@db/app"):
        assert MASKERS[name](line) != line, line


def test_is_secret_reference_reads_shapes_not_names():
    assert identity_redaction.is_secret_reference("secret://a/b")
    assert identity_redaction.is_secret_reference('"vault://kv/x"')
    assert not identity_redaction.is_secret_reference("demo-not-a-real-key-0000")
    assert not identity_redaction.is_secret_reference("$UPPERCASEPASSWORD1")
    assert not identity_redaction.is_secret_reference(None)


# ── PR #437 review: only a WHOLE reference is kept, never a prefix of one ──────────────────────

import pytest  # noqa: E402

from boss_engine.identity.redaction import is_secret_reference, redact_text as _id_mask  # noqa: E402
from boss_engine.services import validators as _v  # noqa: E402
from boss_engine.services.redaction import mask_display as _display  # noqa: E402

_LEAKS = ["password=env:hunter2xyz", "password: ${A}sk_live_abcdef123456",
          "token: //sk_live_abcdef123456", "api_key: secret://ok/path}sk_live_abcdef"]


@pytest.mark.parametrize("line", _LEAKS)
def test_a_value_that_only_starts_like_a_reference_is_masked(line):
    for masker in (_id_mask, _v.mask):
        assert "sk_live" not in masker(line) and "hunter2" not in masker(line), (masker, line)
    assert "sk_live_abcdef123456" not in _display(line)


@pytest.mark.parametrize("value,ok", [
    ("secret://northgate/tenants/lumen-pay/api-key", True), ("${DB_PASSWORD}", True),
    ("env:DB_PASSWORD", True), ("env:hunter2", False), ("${A}sk_live_x", False),
    ("//sk_live_abc", False), ("secret://a b", False), ("vault://kv/app#token", True)])
def test_is_secret_reference_is_a_whole_value_match(value, ok):
    assert is_secret_reference(value) is ok
