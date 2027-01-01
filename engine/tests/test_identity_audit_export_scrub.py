"""No credential or secret material appears in ANY audit export — JSON, CSV or the evidence
bundle — as one class (enterprise basics, P1; IDENTITY.md §8.3, A80).

The guard has three layers, each tested here:
  1. a credential-NAMED details key is refused at write time (AuditWriteRefused), so it can never
     reach an export;
  2. a credential-SHAPED value (every shape the ONE redactor knows: BOSS keys, provider tokens,
     JWTs, bearer headers, PEM private keys, OAuth callback parameters, configured literals) is
     masked at write time, so every export inherits the mask;
  3. the CLASS invariant: running the repo's own redactor over each finished export changes
     NOTHING — the redactor finds no credential left to mask. A new credential shape added to
     identity/redaction.py automatically becomes part of this guard, format by format.
"""
from __future__ import annotations

import base64
import io
import json
import zipfile
from datetime import datetime, timezone

import pytest

from boss_engine.identity import audit, audit_export, redaction, vault
from boss_engine.identity.audit import AuditWriteRefused, Outcome, SecurityEvent
from engine.tests.identity_s5_support import (  # noqa: F401  (db, s5_engine: fixtures)
    ORG,
    community_install,
    db,
    fake_claim,
    s5_engine,
    settings,
)

NOW = datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc)
MASTER_KEY = base64.b64encode(b"scrub-test-master-key-32-bytes!!"[:32]).decode()

#: A configured literal secret (no recognisable shape): registered with the redactor, as the API
#: registers BOSS_API_KEY and friends at boot.
LITERAL = "literal-install-secret-0123456789"

#: Every credential SHAPE the redactor knows, as an attacker (or a sloppy code path) might put one
#: into a detail value or a user agent. Synthetic values only.
CREDENTIALS = (
    "boss_pat_AbCdEf012345",                                         # BOSS personal access token
    "boss_sak_ZyXwVu987654",                                         # BOSS service-account key
    "bss_0123456789abcdefghij",                                      # BOSS session token
    "ghp_Zq8xWv7uTs6rQp5oNm4lKj3iHg2f",                              # GitHub token
    "sk-ant-api03-AbCdEfGhIjKlMnOp",                                 # Anthropic-style key
    "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJib3NzIn0.Zq8xWv7uTs6rQp5o",     # JWT
    "Bearer abcdefghijklmnopqrstuvwxyz",                             # auth scheme value
    "https://cb.example.test/done?code=authcode123&state=state456",  # OAuth callback params
    "-----BEGIN PRIVATE KEY-----\nMIIEvFAKE\n-----END PRIVATE KEY-----",
    f"password={LITERAL}",                                           # key=value pair + literal
)
#: The fragments that must never appear in an export (the shapes above, minus their public stems).
FORBIDDEN = ("boss_pat_AbCdEf", "boss_sak_ZyXwVu", "bss_0123456789", "ghp_Zq8xWv",
             "sk-ant-api03", "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJib3NzIn0",
             "Bearer abcdefghijklmnopqrstuvwxyz", "code=authcode123", "state=state456",
             "BEGIN PRIVATE KEY", LITERAL)


@pytest.fixture(autouse=True)
def master_key(monkeypatch):
    monkeypatch.setenv("BOSS_MASTER_KEY", MASTER_KEY)
    monkeypatch.delenv("BOSS_MASTER_KEY_FILE", raising=False)
    vault.reset_master_key_cache()
    redaction.register_secrets([LITERAL])
    yield
    vault.reset_master_key_cache()


def _claimed(db):
    community_install(db)
    return fake_claim(db, name="Param", email="param@example.com", via="setup_token", now=NOW,
                      cfg=settings())


def _exports(db, ctx) -> dict[str, str]:
    """Every export format as text: the JSON bundle, the CSV, and every text member of the
    evidence zip (audit.json, audit.csv, manifest.json)."""
    bundle = audit.export(ORG, db=db, ctx=ctx)
    out = {"json": json.dumps(bundle, default=str, ensure_ascii=False),
           "csv": audit_export.to_csv(bundle)}
    blob = audit_export.evidence_bundle(ORG, db=db, ctx=ctx)
    zf = zipfile.ZipFile(io.BytesIO(blob))
    for name in ("audit.json", "audit.csv", "manifest.json"):
        out[f"evidence:{name}"] = zf.read(name).decode("utf-8")
    return out


def test_a_credential_named_details_key_never_reaches_an_export(db):
    owner = _claimed(db)
    for key in ("client_secret", "access_token", "password", "samlresponse", "api_key"):
        with pytest.raises(AuditWriteRefused):
            audit.record(SecurityEvent(org_id=ORG, event_type="user.updated",
                                       outcome=Outcome.SUCCESS,
                                       actor_principal_id=owner.principal_id,
                                       details={key: "anything"}), db=db)


def test_no_credential_material_appears_in_any_export_format(db):
    owner = _claimed(db)
    # Shaped credentials arrive through every writable surface an attacker reaches: a detail
    # value under a harmless key, the user agent, and the free-text reason of a detail.
    for i, secret in enumerate(CREDENTIALS):
        audit.record(SecurityEvent(
            org_id=ORG, event_type="user.updated", outcome=Outcome.SUCCESS,
            actor_principal_id=owner.principal_id, actor_kind="user", target_id=f"usr_{i}",
            user_agent=f"agent/1.0 {secret}", ip="192.0.2.9",
            details={"note": secret, "reason": f"saw {secret} in a log line"}), db=db)

    for fmt, text in _exports(db, owner.ctx).items():
        for fragment in FORBIDDEN:
            assert fragment not in text, f"{fragment!r} leaked into the {fmt} export"
        assert redaction.REDACTED in text or fmt == "evidence:manifest.json"


def test_the_class_invariant_the_redactor_finds_nothing_left_in_any_export(db):
    """Format by format: redacting a finished export is a no-op. Every shape the ONE redactor
    (identity/redaction.py) knows — today's and any added later — is already gone. CSV is judged
    cell by cell (its separators are not part of any value; the redactor's own value patterns may
    otherwise read `[REDACTED],,` as one value), JSON whole."""
    import csv as _csv

    owner = _claimed(db)
    for i, secret in enumerate(CREDENTIALS):
        audit.record(SecurityEvent(
            org_id=ORG, event_type="user.updated", outcome=Outcome.SUCCESS,
            actor_principal_id=owner.principal_id, target_id=f"usr_{i}",
            user_agent=f"agent/2.0 {secret}", details={"note": secret}), db=db)
    for fmt, text in _exports(db, owner.ctx).items():
        if fmt.endswith("csv"):
            for row in _csv.reader(io.StringIO(text)):
                for cell in row:
                    assert redaction.redact_text(cell) == cell, (
                        f"the redactor still finds credential material in a {fmt} cell: a shape "
                        f"it knows survived the write-time mask")
        else:
            assert redaction.redact_text(text) == text, (
                f"the redactor still finds credential material in the {fmt} export")
