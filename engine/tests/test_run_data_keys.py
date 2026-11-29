"""Run data keys and their master key providers (BOSSAPP-1522, docs/design/RUN_DATA_ENCRYPTION.md).

Each test fails without the behaviour it names:
  * every provider wraps and unwraps a data key, refuses a wrong AAD, and keeps key material and
    credentials out of reprs and errors; an unreachable provider is transient, a refusal is not;
  * a run's data key is created once (two writers end with the same key), opens after the cache
    is dropped, and is bound to its run: a wrapped key or a sealed value moved elsewhere fails;
  * rotation needs no downtime: old rows open before, during and after the re-wrap; the re-wrap
    is resumable, stalls (never fails rows) on an unreachable provider, marks a row it cannot
    open and keeps that master key readable; a drained key retires; a broken target is refused;
  * a provider-side version change (Vault Transit rotate) is followed, and re-wrapped;
  * the data key cache is bounded and expires;
  * only run_data_keys.py unwraps.
Cloud KMS providers are exercised against fakes of their APIs only: no cloud calls, no spend.
"""
from __future__ import annotations

import ast
import base64
import contextlib
import json
import os
import stat
from pathlib import Path
from typing import Any, Optional

import pytest
from sqlalchemy import text

from boss_engine.identity import key_providers as kp
from boss_engine.identity import run_data_keys as rdk

from engine.tests.identity_s5_support import ORG, base_world, db, events, s5_engine  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
AAD = b"rdk\x1fworkflow_run\x1fwfr_1\x1fproj"
TOKEN = "hvs.not-a-real-token-for-tests"


# ---- fakes of the provider APIs ----------------------------------------------------------------------

class FakeTransit:
    """Vault Transit's encrypt/decrypt/keys/rotate, with versions and associated_data checked."""

    def __init__(self) -> None:
        self.versions = {1: os.urandom(32)}
        self.down = False
        self.calls: list[str] = []

    def latest(self) -> int:
        return max(self.versions)

    def __call__(self, method: str, url: str, headers: dict, body: Optional[bytes], timeout: float):
        self.calls.append(f"{method} {url}")
        if self.down:
            raise OSError("connection refused")
        if headers.get("X-Vault-Token") != TOKEN:
            return 403, b""
        payload = json.loads(body) if body else {}
        path = url.split("/v1/transit/", 1)[1]
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        if path == "keys/boss-run-data" and method == "GET":
            return 200, json.dumps({"data": {"latest_version": self.latest()}}).encode()
        if path == "keys/boss-run-data/rotate":
            self.versions[self.latest() + 1] = os.urandom(32)
            return 204, b""
        if path == "encrypt/boss-run-data":
            v = self.latest()
            nonce = os.urandom(12)
            ct = AESGCM(self.versions[v]).encrypt(nonce, base64.b64decode(payload["plaintext"]),
                                                  base64.b64decode(payload.get("associated_data") or ""))
            blob = base64.b64encode(nonce + ct).decode()
            return 200, json.dumps({"data": {"ciphertext": f"vault:v{v}:{blob}"}}).encode()
        if path == "decrypt/boss-run-data":
            _, v, blob = payload["ciphertext"].split(":", 2)
            raw = base64.b64decode(blob)
            try:
                pt = AESGCM(self.versions[int(v[1:])]).decrypt(
                    raw[:12], raw[12:], base64.b64decode(payload.get("associated_data") or ""))
            except Exception:  # noqa: BLE001
                return 400, b'{"errors":["cipher: message authentication failed"]}'
            return 200, json.dumps({"data": {"plaintext": base64.b64encode(pt).decode()}}).encode()
        return 404, b""


def transit(fake: FakeTransit) -> kp.VaultTransitProvider:
    return kp.VaultTransitProvider("https://vault.test:8200", lambda: TOKEN, transport=fake)


class FakeAwsError(Exception):
    def __init__(self, code: str):
        super().__init__(f"An error occurred ({code}) secret detail")
        self.response = {"Error": {"Code": code, "Message": "secret detail"}}


class FakeKms:
    def __init__(self) -> None:
        self.store: dict[bytes, tuple[bytes, dict]] = {}
        self.fail: Optional[str] = None

    def encrypt(self, *, KeyId, Plaintext, EncryptionContext):
        if self.fail:
            raise FakeAwsError(self.fail)
        blob = os.urandom(24)
        self.store[blob] = (Plaintext, dict(EncryptionContext))
        return {"CiphertextBlob": blob, "KeyId": KeyId}

    def decrypt(self, *, KeyId, CiphertextBlob, EncryptionContext):
        if self.fail:
            raise FakeAwsError(self.fail)
        plain, ctx = self.store.get(CiphertextBlob, (None, None))
        if plain is None or ctx != EncryptionContext:
            raise FakeAwsError("InvalidCiphertextException")
        return {"Plaintext": plain}

    def describe_key(self, *, KeyId):
        return {"KeyMetadata": {"KeyId": KeyId}}


class FakeRest:
    """GCP :encrypt/:decrypt and Azure wrapkey/unwrapkey, plus their metadata token endpoints."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[bytes, Any]] = {}
        self.token_calls = 0

    def __call__(self, method: str, url: str, headers: dict, body: Optional[bytes], timeout: float):
        if "metadata" in url or "169.254.169.254" in url:
            self.token_calls += 1
            return 200, json.dumps({"access_token": "platform-token", "expires_in": 3600}).encode()
        if headers.get("Authorization") != "Bearer platform-token":
            return 401, b""
        payload = json.loads(body) if body else {}
        if url.endswith(":encrypt"):
            handle = base64.b64encode(os.urandom(16)).decode()
            self.store[handle] = (base64.b64decode(payload["plaintext"]), payload["additionalAuthenticatedData"])
            return 200, json.dumps({"ciphertext": handle,
                                    "name": url.split("/v1/", 1)[1][:-8] + "/cryptoKeyVersions/3"}).encode()
        if url.endswith(":decrypt"):
            plain, aad = self.store.get(payload["ciphertext"], (None, None))
            if plain is None or aad != payload["additionalAuthenticatedData"]:
                return 400, b""
            return 200, json.dumps({"plaintext": base64.b64encode(plain).decode()}).encode()
        if "/wrapkey" in url:
            handle = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
            self.store[handle] = (base64.urlsafe_b64decode(payload["value"] + "=="), None)
            return 200, json.dumps({"kid": "https://kv.vault.azure.net/keys/boss/v7", "value": handle}).encode()
        if "/unwrapkey" in url:
            plain, _ = self.store.get(payload["value"], (None, None))
            if plain is None:
                return 400, b""
            return 200, json.dumps({"value": base64.urlsafe_b64encode(plain).decode().rstrip("=")}).encode()
        return 404, b""


# ---- providers without a database --------------------------------------------------------------------

def test_the_file_keyring_wraps_refuses_a_wrong_aad_and_never_shows_a_key(tmp_path):
    key_id = kp.create_file_key(tmp_path)
    path = next(tmp_path.glob("*.key"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and key_id.startswith("file:")
    raw = path.read_text().strip()
    provider = kp.FileKeyProvider(tmp_path)
    dek = os.urandom(32)
    wrapped = provider.wrap(dek, AAD)
    assert wrapped.master_key_id == key_id and provider.unwrap(wrapped, AAD) == dek
    with pytest.raises(kp.KeyUnwrapRefused):
        provider.unwrap(wrapped, AAD + b"x")
    assert raw not in repr(provider) and raw not in repr(wrapped) and key_id not in raw
    second = kp.create_file_key(tmp_path)
    with pytest.raises(kp.KeyProviderMisconfigured):     # two keys and no active one: never guess
        kp.FileKeyProvider(tmp_path).wrap(dek, AAD)
    both = kp.FileKeyProvider(tmp_path, active_key_id=second)
    assert both.wrap(dek, AAD).master_key_id == second and both.unwrap(wrapped, AAD) == dek


def test_vault_transit_binds_the_aad_maps_failures_and_keeps_the_token_out_of_errors():
    fake = FakeTransit()
    provider = transit(fake)
    dek = os.urandom(32)
    wrapped = provider.wrap(dek, AAD)
    assert wrapped.master_key_id == "vault-transit:transit/boss-run-data:v1"
    assert provider.unwrap(wrapped, AAD) == dek
    with pytest.raises(kp.KeyUnwrapRefused) as refused:
        provider.unwrap(wrapped, b"another run")
    assert not refused.value.transient
    assert provider.rotate() == "vault-transit:transit/boss-run-data:v2"
    assert provider.wrap(dek, AAD).master_key_id.endswith(":v2")
    assert provider.unwrap(wrapped, AAD) == dek            # the old version still decrypts
    fake.down = True
    with pytest.raises(kp.KeyProviderUnavailable) as down:
        provider.wrap(dek, AAD)
    assert down.value.transient
    for exc in (refused.value, down.value):
        assert TOKEN not in str(exc) and "authentication failed" not in str(exc)
    assert TOKEN not in repr(provider)


def test_aws_kms_uses_a_digest_context_and_maps_errors_without_their_message():
    kms = FakeKms()
    provider = kp.AwsKmsProvider("arn:aws:kms:eu-west-1:000000000000:key/test", client=kms)
    dek = os.urandom(32)
    wrapped = provider.wrap(dek, AAD)
    assert provider.unwrap(wrapped, AAD) == dek
    (_, ctx), = kms.store.values()
    assert ctx == {"boss-aad-sha256": kp.aad_digest(AAD)} and b"wfr_1" not in json.dumps(ctx).encode()
    with pytest.raises(kp.KeyUnwrapRefused):
        provider.unwrap(wrapped, b"another run")
    kms.fail = "ThrottlingException"
    with pytest.raises(kp.KeyProviderUnavailable) as slow:
        provider.wrap(dek, AAD)
    kms.fail = "AccessDeniedException"
    with pytest.raises(kp.KeyUnwrapRefused) as denied:
        provider.wrap(dek, AAD)
    assert "secret detail" not in str(slow.value) + str(denied.value)


def test_gcp_and_azure_round_trip_with_the_platform_token_cached():
    rest = FakeRest()
    gcp = kp.GcpKmsProvider("projects/p/locations/l/keyRings/r/cryptoKeys/k", transport=rest)
    dek = os.urandom(32)
    wrapped = gcp.wrap(dek, AAD)
    assert wrapped.master_key_id.endswith("/cryptoKeyVersions/3") and gcp.unwrap(wrapped, AAD) == dek
    with pytest.raises(kp.KeyUnwrapRefused):
        gcp.unwrap(wrapped, b"another run")
    azure = kp.AzureKeyVaultProvider("https://kv.vault.azure.net/keys/boss", transport=rest)
    wrapped = azure.wrap(dek, AAD)
    assert wrapped.master_key_id == "azure-keyvault:https://kv.vault.azure.net/keys/boss/v7"
    assert azure.unwrap(wrapped, AAD) == dek
    assert rest.token_calls == 2      # one per provider, then cached


def test_build_provider_reads_config_and_refuses_unknown_kinds(tmp_path):
    env = {kp.PROVIDER_ENV: "vault-transit", "BOSS_RUN_DATA_VAULT_ADDR": "https://v:8200",
           "BOSS_RUN_DATA_VAULT_TOKEN": TOKEN}
    built = kp.build_provider("vault-transit", None, environ=env, transport=FakeTransit())
    assert built.key_ref() == "transit/boss-run-data" and built.current_key_id().endswith(":v1")
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.configured_provider_kind({kp.PROVIDER_ENV: "rot13"})
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.build_provider("aws-kms", None, environ={})


# ---- with the database -------------------------------------------------------------------------------

PROJECT = "boss-dogfood"


@pytest.fixture()
def world(db, tmp_path):  # noqa: F811
    base_world(db)
    db.execute(text("DELETE FROM run_data_keys"))
    db.execute(text("DELETE FROM run_data_master_keys"))
    rdk.forget()
    fake = FakeTransit()
    env = {kp.KEYRING_DIR_ENV: str(tmp_path / "keys"), "BOSS_RUN_DATA_VAULT_ADDR": "https://vault.test:8200",
           "BOSS_RUN_DATA_VAULT_TOKEN": TOKEN}

    def factory(kind, key_ref, *, environ=None):
        return kp.build_provider(kind, key_ref, environ=environ, transport=fake)

    keyring = rdk.Keyring(environ=env, factory=factory)
    yield db, keyring, fake, env
    rdk.forget()


def _key(conn, keyring, scope="wfr_1", project=PROJECT):
    return rdk.data_key(conn, scope_kind="workflow_run", scope_id=scope, project_id=project, keyring=keyring)


def _begin(conn):
    @contextlib.contextmanager
    def begin():
        yield conn
    return begin


def test_first_use_creates_the_file_key_registers_it_and_seals_a_runs_values(world):
    conn, keyring, _, env = world
    active = rdk.ensure_active_master_key(conn, keyring)
    assert active.startswith("file:") and len(list(Path(env[kp.KEYRING_DIR_ENV]).glob("*.key"))) == 1
    assert [e["target_id"] for e in events(conn, "run_data.master_key_registered")] == [active]
    key = _key(conn, keyring)
    sealed = rdk.seal(key, b'{"diff": "secret code"}', table="workflow_step_runs", column="output", row_id="wsr_1")
    assert b"secret code" not in sealed
    rdk.forget()
    again = _key(conn, keyring)
    assert again.id == key.id
    assert rdk.open_sealed(again, sealed, table="workflow_step_runs", column="output",
                           row_id="wsr_1") == b'{"diff": "secret code"}'
    for moved in ({"table": "agent_turns", "column": "output", "row_id": "wsr_1"},
                  {"table": "workflow_step_runs", "column": "input", "row_id": "wsr_1"},
                  {"table": "workflow_step_runs", "column": "output", "row_id": "wsr_2"}):
        with pytest.raises(rdk.RunDataKeyError):
            rdk.open_sealed(again, sealed, **moved)
    other = _key(conn, keyring, scope="wfr_2")
    with pytest.raises(rdk.RunDataKeyError):
        rdk.open_sealed(other, sealed, table="workflow_step_runs", column="output", row_id="wsr_1")
    assert rdk.data_key(conn, scope_kind="workflow_run", scope_id="wfr_none", project_id=PROJECT,
                        create=False, keyring=keyring) is None
    assert repr(key._key) not in repr(key)


def test_a_wrapped_key_moved_to_another_run_or_project_is_refused(world):
    conn, keyring, _, _ = world
    _key(conn, keyring, scope="wfr_a")
    _key(conn, keyring, scope="wfr_b")
    conn.execute(text("UPDATE run_data_keys SET wrapped = (SELECT wrapped FROM run_data_keys WHERE scope_id = 'wfr_a'), "
                    "binding = (SELECT binding FROM run_data_keys WHERE scope_id = 'wfr_a') WHERE scope_id = 'wfr_b'"))
    rdk.forget()
    with pytest.raises(rdk.RunDataKeyError) as moved:
        _key(conn, keyring, scope="wfr_b")
    assert moved.value.code.startswith("unwrap_failed")
    with pytest.raises(rdk.RunDataKeyError):
        _key(conn, keyring, scope="wfr_a", project="another-project")


def test_rotation_needs_no_downtime_rewraps_and_retires_the_old_key(world):
    conn, keyring, _, env = world
    old = rdk.ensure_active_master_key(conn, keyring)
    keys = {s: _key(conn, keyring, scope=s) for s in ("wfr_1", "wfr_2", "wfr_3")}
    sealed = rdk.seal(keys["wfr_1"], b"before", table="t", column="c", row_id="r")
    new = rdk.rotate(conn, mint=True, keyring=keyring)
    assert new != old and rdk.status(conn)["to_rewrap"] == 3
    rdk.forget()
    assert _key(conn, keyring, scope="wfr_1").id == keys["wfr_1"].id       # still opens mid-rotation
    assert _key(conn, keyring, scope="wfr_new").master_key_id == new       # new runs: new key
    assert rdk.retire_drained(conn) == []                                  # not drained yet
    first = rdk.rewrap_batch(conn, limit=2, keyring=keyring)
    assert first.rewrapped == 2 and rdk.status(conn)["to_rewrap"] == 1     # resumable in batches
    rest = rdk.rewrap_all(_begin(conn), keyring=keyring)
    assert rest.rewrapped == 1 and rdk.status(conn)["to_rewrap"] == 0
    assert rdk.retire_drained(conn) == [old]
    for path in Path(env[kp.KEYRING_DIR_ENV]).glob(f"{old.split(':')[1]}.key"):
        path.unlink()                                                    # the old key is gone…
    rdk.forget()
    fresh = rdk.Keyring(environ=env)
    key = _key(conn, fresh, scope="wfr_1")                                 # …and every run still opens
    assert rdk.open_sealed(key, sealed, table="t", column="c", row_id="r") == b"before"
    types = [e["event_type"] for e in events(conn) if e["event_type"].startswith("run_data.")]
    assert types == ["run_data.master_key_registered", "run_data.master_key_rotated",
                     "run_data.master_key_retired"]


def test_rotation_to_another_provider_and_a_provider_side_version_change(world):
    conn, keyring, fake, _ = world
    rdk.ensure_active_master_key(conn, keyring)
    _key(conn, keyring, scope="wfr_1")
    v1 = rdk.rotate(conn, to_provider="vault-transit", keyring=keyring)
    assert v1 == "vault-transit:transit/boss-run-data:v1"
    assert rdk.rewrap_all(_begin(conn), keyring=keyring).rewrapped == 1
    fake.versions[2] = os.urandom(32)                       # rotated in Vault, not from BOSS
    rdk.forget()
    assert _key(conn, keyring, scope="wfr_2").master_key_id.endswith(":v2")
    st = rdk.status(conn)
    assert st["active"].endswith(":v2") and st["to_rewrap"] == 1
    assert rdk.rewrap_all(_begin(conn), keyring=keyring).rewrapped == 1
    assert v1 in rdk.retire_drained(conn)
    assert rdk.rotate(conn, mint=True, keyring=keyring).endswith(":v3")   # Transit rotate from BOSS


def test_an_unreachable_provider_stalls_the_rewrap_and_a_bad_row_is_marked_not_retried(world):
    conn, keyring, fake, _ = world
    rdk.ensure_active_master_key(conn, keyring)
    for s in ("wfr_1", "wfr_2", "wfr_3"):
        _key(conn, keyring, scope=s)
    old = rdk.status(conn)["active"]
    rdk.rotate(conn, to_provider="vault-transit", keyring=keyring)
    fake.down = True
    stalled = rdk.rewrap_batch(conn, keyring=keyring)
    assert stalled.stalled and stalled.rewrapped == 0 and stalled.failed == 0
    assert rdk.status(conn)["to_rewrap"] == 3                 # nothing lost, nothing marked
    fake.down = False
    conn.execute(text("UPDATE run_data_keys SET binding = '\\x00'::bytea WHERE scope_id = 'wfr_2'"))
    done = rdk.rewrap_all(_begin(conn), keyring=keyring)
    assert (done.rewrapped, done.failed) == (2, 1)
    assert rdk.rewrap_all(_begin(conn), keyring=keyring).failed == 0      # never retried in a loop
    assert rdk.retire_drained(conn) == []                     # the bad row still names the old key
    assert [e["details"]["reason"] for e in events(conn, "run_data.decrypt_failed")] == ["binding_mismatch"]
    assert old in [k["master_key_id"] for k in rdk.status(conn)["master_keys"] if k["status"] == "retiring"]


def test_a_target_that_cannot_unwrap_is_refused_before_it_becomes_active(world):
    conn, keyring, fake, _ = world
    active = rdk.ensure_active_master_key(conn, keyring)
    fake.down = True
    with pytest.raises(rdk.RunDataKeyError) as refused:
        rdk.rotate(conn, to_provider="vault-transit", keyring=keyring)
    assert refused.value.transient and rdk.status(conn)["active"] == active
    with pytest.raises(rdk.RunDataKeyError):
        rdk.rotate(conn, to_provider="aws-kms", mint=True, keyring=keyring)


def test_the_data_key_cache_is_bounded_and_expires(world, monkeypatch):
    conn, keyring, _, _ = world
    monkeypatch.setattr(rdk, "CACHE_MAX", 5)
    for i in range(12):
        _key(conn, keyring, scope=f"wfr_{i}")
    assert rdk.cache_size() == 5
    monkeypatch.setattr(rdk, "CACHE_TTL_S", -1.0)
    rdk.forget()
    _key(conn, keyring, scope="wfr_0")
    assert rdk._cache_get(("workflow_run", "wfr_0")) is None   # noqa: SLF001 — expired at once


# ---- structure ---------------------------------------------------------------------------------------

def test_only_run_data_keys_unwraps_a_run_data_key():
    """No module but run_data_keys.py calls a provider's `unwrap` or reaches its private openers
    (the same rule as the vault's R9). `inspect.unwrap` is not a key."""
    allowed = {("identity", "run_data_keys.py"), ("identity", "key_providers.py")}
    offenders = []
    for root in (ROOT / "engine" / "boss_engine", ROOT / "apps" / "api" / "app", ROOT / "apps" / "worker"):
        for path in root.rglob("*.py"):
            if (path.parent.name, path.name) in allowed or "tests" in path.parts:
                continue
            source = path.read_text(encoding="utf-8")
            if "unwrap" not in source and "_open_row" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Attribute) and node.attr in ("unwrap", "_unwrap", "_open_row") and not (
                        isinstance(node.value, ast.Name) and node.value.id == "inspect"):
                    offenders.append(f"{path}:{node.lineno}")
                if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("run_data_keys") and \
                        any(a.name in ("_unwrap", "_open_row") for a in node.names):
                    offenders.append(f"{path}:{node.lineno}")
    assert offenders == []


def test_no_provider_error_or_repr_can_carry_material():
    for cls in (kp.FileKeyProvider, kp.VaultTransitProvider, kp.AwsKmsProvider, kp.GcpKmsProvider,
                kp.AzureKeyVaultProvider):
        assert "__repr__" in cls.__dict__, cls
    source = (ROOT / "engine/boss_engine/identity/key_providers.py").read_text()
    import re

    assert not re.search(r"\b(log|logger|logging)\.\w+\(|\bprint\(", source)
