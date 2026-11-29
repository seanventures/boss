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


ARN_A = "arn:aws:kms:eu-west-1:000000000000:key/aaaa"
ARN_B = "arn:aws:kms:eu-west-1:000000000000:key/bbbb"


class FakeKms:
    """Encrypt/Decrypt/DescribeKey, with aliases resolving to key ARNs."""

    def __init__(self) -> None:
        self.store: dict[bytes, tuple[bytes, dict, str]] = {}
        self.aliases = {"alias/boss": ARN_A}
        self.fail: Optional[str] = None
        self.calls: list[str] = []

    def _arn(self, key: str) -> str:
        return self.aliases.get(key, key)

    def encrypt(self, *, KeyId, Plaintext, EncryptionContext):
        self.calls.append(f"encrypt {KeyId}")
        if self.fail:
            raise FakeAwsError(self.fail)
        blob = os.urandom(24)
        self.store[blob] = (Plaintext, dict(EncryptionContext), self._arn(KeyId))
        return {"CiphertextBlob": blob, "KeyId": self._arn(KeyId)}

    def decrypt(self, *, KeyId, CiphertextBlob, EncryptionContext):
        self.calls.append(f"decrypt {KeyId}")
        if self.fail:
            raise FakeAwsError(self.fail)
        plain, ctx, arn = self.store.get(CiphertextBlob, (None, None, None))
        if plain is None or ctx != EncryptionContext:
            raise FakeAwsError("InvalidCiphertextException")
        if arn != self._arn(KeyId):
            raise FakeAwsError("IncorrectKeyException")
        return {"Plaintext": plain}

    def describe_key(self, *, KeyId):
        self.calls.append(f"describe {KeyId}")
        return {"KeyMetadata": {"KeyId": KeyId, "Arn": self._arn(KeyId)}}


class FakeRest:
    """GCP :encrypt/:decrypt and Azure wrapkey/unwrapkey, plus their metadata token endpoints."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[bytes, Any]] = {}
        self.token_calls = 0
        self.urls: list[str] = []

    def __call__(self, method: str, url: str, headers: dict, body: Optional[bytes], timeout: float):
        self.urls.append(url)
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
        if method == "GET" and "/keys/" in url:
            return 200, json.dumps({"key": {"kid": url.split("?")[0]}, "attributes": {"enabled": True}}).encode()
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
    provider = kp.AwsKmsProvider(ARN_A, client=kms)
    dek = os.urandom(32)
    wrapped = provider.wrap(dek, AAD)
    assert provider.unwrap(wrapped, AAD) == dek
    (_, ctx, _), = kms.store.values()
    assert ctx == {"boss-aad-sha256": kp.aad_digest(AAD)} and b"wfr_1" not in json.dumps(ctx).encode()
    with pytest.raises(kp.KeyUnwrapRefused):
        provider.unwrap(wrapped, b"another run")
    kms.fail = "ThrottlingException"
    with pytest.raises(kp.KeyProviderUnavailable) as slow:
        provider.wrap(dek, AAD)
    kms.fail = "AccessDeniedException"
    with pytest.raises(kp.KeyProviderDenied) as denied:     # every key, not this row
        provider.wrap(dek, AAD)
    for code in ("DisabledException", "KMSInvalidStateException", "NotFoundException"):
        kms.fail = code
        with pytest.raises(kp.KeyProviderDenied):
            provider.unwrap(wrapped, AAD)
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
    assert azure.health()["ok"] and any(u.startswith("https://kv.vault.azure.net/keys/boss?") for u in rest.urls)


def test_build_provider_reads_config_and_refuses_unknown_kinds(tmp_path):
    env = {kp.PROVIDER_ENV: "vault-transit", "BOSS_RUN_DATA_VAULT_ADDR": "https://v:8200",
           "BOSS_RUN_DATA_VAULT_TOKEN": TOKEN}
    built = kp.build_provider("vault-transit", None, environ=env, transport=FakeTransit())
    assert built.key_ref() == "transit/boss-run-data" and built.current_key_id().endswith(":v1")
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.configured_provider_kind({kp.PROVIDER_ENV: "rot13"})
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.build_provider("aws-kms", None, environ={})


def test_no_credential_goes_to_a_key_or_url_the_configuration_does_not_name():
    """A row in the database (a registry key_ref, a master_key_id) cannot point a credential
    anywhere: Azure's bearer, Vault's token, AWS's signed calls and GCP's token go only to the
    configured key, and anything else is refused BEFORE a request is made."""
    rest = FakeRest()
    azure = kp.AzureKeyVaultProvider("https://kv.vault.azure.net/keys/boss", transport=rest)
    for kid in ("https://attacker.example/keys/boss/v1", "https://kv.vault.azure.net/keys/other/v1",
                "https://kv.vault.azure.net.attacker.example/keys/boss/v1", "http://kv.vault.azure.net/keys/boss/v1"):
        before = len(rest.urls)
        with pytest.raises(kp.KeyProviderDenied):
            azure.unwrap(kp.WrappedKey("azure-keyvault", f"azure-keyvault:{kid}", b"x"), AAD)
        assert len(rest.urls) == before, kid                   # nothing sent, not even a token fetch
    env = {"BOSS_RUN_DATA_AZURE_KEY_ID": "https://kv.vault.azure.net/keys/boss",
           "BOSS_RUN_DATA_VAULT_ADDR": "https://vault.test:8200", "BOSS_RUN_DATA_VAULT_TOKEN": TOKEN,
           "BOSS_RUN_DATA_AWS_KMS_KEY_ID": ARN_A, "BOSS_RUN_DATA_GCP_KMS_KEY": "projects/p/locations/l/keyRings/r/cryptoKeys/k"}
    for kind, ref in (("azure-keyvault", "https://attacker.example/keys/boss"),
                      ("vault-transit", "transit/other"), ("vault-transit", "../sys/raw"),
                      ("aws-kms", "arn:aws:kms:eu-west-1:999999999999:key/theirs"),
                      ("gcp-kms", "projects/other/locations/l/keyRings/r/cryptoKeys/k")):
        with pytest.raises(kp.KeyProviderDenied):
            kp.build_provider(kind, ref, environ=env, transport=rest, aws_client=FakeKms())
    assert kp.build_provider("azure-keyvault", "https://kv.vault.azure.net/keys/boss/v7", environ=env,
                             transport=rest).key_ref() == "https://kv.vault.azure.net/keys/boss"
    kms = FakeKms()
    aws = kp.AwsKmsProvider(ARN_A, client=kms)
    with pytest.raises(kp.KeyProviderDenied):
        aws.unwrap(kp.WrappedKey("aws-kms", "aws-kms:arn:aws:kms:eu-west-1:999999999999:key/theirs", b"x"), AAD)
    assert not any(c.startswith("decrypt") for c in kms.calls)
    fake = FakeTransit()
    with pytest.raises(kp.KeyProviderDenied):
        transit(fake).unwrap(kp.WrappedKey("vault-transit", "vault-transit:other/key:v1", b"vault:v1:x"), AAD)
    assert not any("decrypt" in c for c in fake.calls)


def test_aws_names_the_key_arn_and_follows_a_retargeted_alias():
    kms = FakeKms()
    provider = kp.AwsKmsProvider("alias/boss", client=kms, allowed=["alias/boss", ARN_A])
    assert provider.current_key_id() == f"aws-kms:{ARN_A}"          # DescribeKey resolves the alias
    old = provider.wrap(os.urandom(32), AAD)
    assert old.master_key_id == f"aws-kms:{ARN_A}"
    kms.aliases["alias/boss"] = ARN_B                                   # retargeted in AWS
    fresh = kp.AwsKmsProvider("alias/boss", client=kms, allowed=["alias/boss", ARN_A])
    assert fresh.wrap(os.urandom(32), AAD).master_key_id == f"aws-kms:{ARN_B}"
    assert len(fresh.unwrap(old, AAD)) == 32                            # the old ARN is still allowed
    narrow = kp.AwsKmsProvider("alias/boss", client=kms)
    with pytest.raises(kp.KeyProviderDenied):                           # …or the registry records it
        narrow.unwrap(old, AAD)
    narrow.allow_registered(f"aws-kms:{ARN_A}", "alias/other")          # a ref it is not configured with
    with pytest.raises(kp.KeyProviderDenied):
        narrow.unwrap(old, AAD)
    narrow.allow_registered(f"aws-kms:{ARN_A}", "alias/boss")
    assert len(narrow.unwrap(old, AAD)) == 32


def test_aws_keeps_working_in_a_running_process_when_the_alias_moves(monkeypatch):
    """(a) The process that wraps under the new ARN unwraps it at once; (b) another process that
    resolved the alias before the move re-resolves it on the first unknown ARN."""
    kms = FakeKms()
    wrapper = kp.AwsKmsProvider("alias/boss", client=kms)
    other = kp.AwsKmsProvider("alias/boss", client=kms)
    assert len(other.unwrap(wrapper.wrap(os.urandom(32), AAD), AAD)) == 32       # resolved {A}
    kms.aliases["alias/boss"] = ARN_B
    moved = wrapper.wrap(os.urandom(32), AAD)
    assert moved.master_key_id == f"aws-kms:{ARN_B}" and len(wrapper.unwrap(moved, AAD)) == 32
    monkeypatch.setattr(kp.AwsKmsProvider, "REFRESH_S", -1.0)
    assert len(other.unwrap(moved, AAD)) == 32


def test_vault_needs_https_unless_loopback_or_opted_in_and_key_ids_match_whole():
    for addr in ("http://vault.internal:8200", "ftp://vault:8200", "https://", "vault:8200"):
        with pytest.raises(kp.KeyProviderMisconfigured):
            kp.VaultTransitProvider(addr, lambda: TOKEN, transport=FakeTransit())
    for addr in ("http://127.0.0.1:8200", "http://localhost:8200", "http://[::1]:8200"):
        kp.VaultTransitProvider(addr, lambda: TOKEN, transport=FakeTransit())
    kp.VaultTransitProvider("http://vault.internal:8200", lambda: TOKEN, transport=FakeTransit(), allow_http=True)
    env = {"BOSS_RUN_DATA_VAULT_ADDR": "http://vault.internal:8200", "BOSS_RUN_DATA_VAULT_TOKEN": TOKEN}
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.build_provider("vault-transit", None, environ=env)
    kp.build_provider("vault-transit", None, environ={**env, kp.VAULT_ALLOW_HTTP_ENV: "1"})
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.AzureKeyVaultProvider("https://kv.vault.azure.net/keys/boss\n")
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.GcpKmsProvider("projects/p/locations/l/keyRings/r/cryptoKeys/k\n")
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.build_provider("vault-transit", "transit/boss-run-data\n", environ={**env, kp.VAULT_ALLOW_HTTP_ENV: "1"})


def test_the_file_keyring_refuses_loose_permissions_and_drops_deleted_keys(tmp_path, monkeypatch):
    directory = tmp_path / "keys"
    key_id = kp.create_file_key(directory)
    path = next(directory.glob("*.key"))
    os.chmod(path, 0o644)
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.FileKeyProvider(directory)
    os.chmod(path, 0o600)
    os.chmod(directory, 0o777)
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.FileKeyProvider(directory)
    os.chmod(directory, 0o700)
    provider = kp.FileKeyProvider(directory)
    wrapped = provider.wrap(os.urandom(32), AAD)
    monkeypatch.setattr(kp, "_RELOAD_S", -1.0)
    path.unlink()
    with pytest.raises(kp.KeyProviderDenied) as gone:                   # provider-wide, not this row
        provider.unwrap(wrapped, AAD)
    assert not gone.value.row_specific and key_id not in provider.key_ids()
    assert kp.keyring_in_backed_up_volume("/var/lib/boss/identity/run-data-keys")
    assert not kp.keyring_in_backed_up_volume("/var/lib/boss/run-data-keys")


def test_the_keyring_backup_is_0600_never_overwrites_and_holds_the_keys(tmp_path):
    import tarfile

    directory = tmp_path / "keys"
    kp.create_file_key(directory)
    kp.create_file_key(directory)
    out = tmp_path / "keyring.tar"
    assert kp.export_keyring(directory, out) == 2
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with tarfile.open(out) as tar:
        assert sorted(tar.getnames()) == sorted(p.name for p in directory.glob("*.key"))
    with pytest.raises(FileExistsError):
        kp.export_keyring(directory, out)
    with pytest.raises(kp.KeyProviderMisconfigured):
        kp.export_keyring(directory, directory / "inside.tar")


class _IgnoresAad:
    """A provider that unwraps whatever AAD it is given: the canary's negative probe refuses it."""

    kind = "file"
    binds_aad = True

    def wrap(self, dek, aad):
        return kp.WrappedKey("file", "file:loose", dek)

    def unwrap(self, wrapped, aad):
        return bytes(wrapped.blob)

    def current_key_id(self):
        return "file:loose"

    def key_ref(self):
        return "file:loose"


def test_the_canary_refuses_a_provider_that_ignores_the_aad():
    with pytest.raises(rdk.RunDataKeyError) as refused:
        rdk._canary(_IgnoresAad())   # noqa: SLF001
    assert refused.value.code == "canary_aad_not_bound"


# ---- with the database -------------------------------------------------------------------------------

PROJECT = "boss-dogfood"


@pytest.fixture()
def world(db, tmp_path):  # noqa: F811
    base_world(db)
    db.execute(text("DELETE FROM run_data_keys"))
    db.execute(text("DELETE FROM run_data_master_keys"))
    rdk.forget()
    fake = FakeTransit()
    rest = FakeRest()
    kms = FakeKms()
    env = {kp.KEYRING_DIR_ENV: str(tmp_path / "keys"), "BOSS_RUN_DATA_VAULT_ADDR": "https://vault.test:8200",
           "BOSS_RUN_DATA_VAULT_TOKEN": TOKEN,
           "BOSS_RUN_DATA_GCP_KMS_KEY": "projects/p/locations/l/keyRings/r/cryptoKeys/k"}

    def factory(kind, key_ref, *, environ=None):
        return kp.build_provider(kind, key_ref, environ=environ, transport=rest if kind == "gcp-kms" else fake,
                                 aws_client=kms)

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
    assert new != old and rdk.status(conn, keyring)["to_rewrap"] == 3
    rdk.forget()
    assert _key(conn, keyring, scope="wfr_1").id == keys["wfr_1"].id       # still opens mid-rotation
    assert _key(conn, keyring, scope="wfr_new").master_key_id == new       # new runs: new key
    assert rdk.retire_drained(conn) == []                                  # not drained yet
    first = rdk.rewrap_batch(conn, limit=2, keyring=keyring)
    assert first.rewrapped == 2 and rdk.status(conn, keyring)["to_rewrap"] == 1     # resumable in batches
    rest = rdk.rewrap_all(_begin(conn), keyring=keyring)
    assert rest.rewrapped == 1 and rdk.status(conn, keyring)["to_rewrap"] == 0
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
    st = rdk.status(conn, keyring)                          # met by a writer: pending, not switched
    assert st["active"] == v1 and st["rotation_in_progress"]
    assert {k["master_key_id"]: k["status"] for k in st["master_keys"]}[v1[:-1] + "2"] == "pending"
    assert rdk.rewrap_all(_begin(conn), keyring=keyring).rewrapped == 1     # promotes, then moves v1's
    st = rdk.status(conn, keyring)
    assert st["active"].endswith(":v2") and st["to_rewrap"] == 0
    assert v1 in rdk.retire_drained(conn)
    assert rdk.rotate(conn, mint=True, keyring=keyring).endswith(":v3")   # Transit rotate from BOSS


def test_an_unreachable_provider_stalls_the_rewrap_and_a_bad_row_is_marked_not_retried(world):
    conn, keyring, fake, _ = world
    rdk.ensure_active_master_key(conn, keyring)
    for s in ("wfr_1", "wfr_2", "wfr_3"):
        _key(conn, keyring, scope=s)
    old = rdk.status(conn, keyring)["active"]
    rdk.rotate(conn, to_provider="vault-transit", keyring=keyring)
    fake.down = True
    stalled = rdk.rewrap_batch(conn, keyring=keyring)
    assert stalled.stalled and stalled.rewrapped == 0 and stalled.failed == 0
    assert rdk.status(conn, keyring)["to_rewrap"] == 3                 # nothing lost, nothing marked
    fake.down = False
    conn.execute(text("UPDATE run_data_keys SET binding = '\\x00'::bytea WHERE scope_id = 'wfr_2'"))
    done = rdk.rewrap_all(_begin(conn), keyring=keyring)
    assert (done.rewrapped, done.failed) == (2, 1)
    assert rdk.rewrap_all(_begin(conn), keyring=keyring).failed == 0      # never retried in a loop
    assert rdk.retire_drained(conn) == []                     # the bad row still names the old key
    assert [e["details"]["reason"] for e in events(conn, "run_data.decrypt_failed")] == ["binding_mismatch"]
    assert old in [k["master_key_id"] for k in rdk.status(conn, keyring)["master_keys"] if k["status"] == "retiring"]


def test_a_target_that_cannot_unwrap_is_refused_before_it_becomes_active(world):
    conn, keyring, fake, _ = world
    active = rdk.ensure_active_master_key(conn, keyring)
    fake.down = True
    with pytest.raises(rdk.RunDataKeyError) as refused:
        rdk.rotate(conn, to_provider="vault-transit", keyring=keyring)
    assert refused.value.transient and rdk.status(conn, keyring)["active"] == active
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


def test_a_provider_wide_refusal_stalls_marks_no_row_and_marked_rows_can_be_retried(world, monkeypatch):
    conn, keyring, fake, env = world
    rdk.ensure_active_master_key(conn, keyring)
    for scope in ("wfr_1", "wfr_2"):
        _key(conn, keyring, scope=scope)
    rdk.rotate(conn, to_provider="vault-transit", keyring=keyring)
    env["BOSS_RUN_DATA_VAULT_TOKEN"] = "revoked"                 # Vault now answers 403 to BOSS
    revoked = rdk.rewrap_batch(conn, keyring=keyring)
    assert revoked.stalled and (revoked.rewrapped, revoked.failed) == (0, 0)
    env["BOSS_RUN_DATA_VAULT_TOKEN"] = TOKEN
    monkeypatch.setattr(kp, "_RELOAD_S", -1.0)
    for path in Path(env[kp.KEYRING_DIR_ENV]).glob("*.key"):
        path.unlink()                                            # the old key file is gone
    gone = rdk.rewrap_batch(conn, keyring=keyring)
    assert gone.stalled and "key_not_in_keyring" in gone.stalled and gone.failed == 0
    assert rdk.status(conn, keyring)["rewrap_errors"] == 0
    assert events(conn, "run_data.decrypt_failed") == []         # no critical event per row
    conn.execute(text("UPDATE run_data_keys SET rewrap_error = 'binding_mismatch' WHERE scope_id = 'wfr_1'"))
    assert rdk.retry_rewrap_errors(conn) == 1 and rdk.status(conn, keyring)["rewrap_errors"] == 0
    assert [e["details"]["rows"] for e in events(conn, "run_data.rewrap_retried")] == [1]


def test_a_registry_key_the_configuration_does_not_allow_is_a_provider_failure_not_a_crash(world):
    conn, keyring, _, env = world
    rdk.ensure_active_master_key(conn, keyring)
    _key(conn, keyring, scope="wfr_1")
    rdk.rotate(conn, to_provider="vault-transit", keyring=keyring)
    _key(conn, keyring, scope="wfr_2")
    conn.execute(text("UPDATE run_data_master_keys SET key_ref = 'transit/elsewhere' WHERE provider = 'vault-transit'"))
    rdk.forget()
    fresh = rdk.Keyring(environ=env, factory=keyring._factory)   # noqa: SLF001
    with pytest.raises(rdk.RunDataKeyError) as refused:
        _key(conn, fresh, scope="wfr_2")
    assert not refused.value.row_specific and "key_not_allowed" in refused.value.code
    stalled = rdk.rewrap_batch(conn, keyring=fresh)
    assert stalled.stalled and stalled.failed == 0


def test_every_org_audits_a_master_key_and_one_registered_before_any_org_is_audited_late(world, monkeypatch):
    conn, keyring, _, _ = world
    conn.execute(text("INSERT INTO orgs (id, name) VALUES ('org_rdk_second', 'Second') ON CONFLICT DO NOTHING"))
    real = rdk._orgs   # noqa: SLF001
    monkeypatch.setattr(rdk, "_orgs", lambda _conn: [])
    active = rdk.ensure_active_master_key(conn, keyring)
    assert events(conn, "run_data.master_key_registered") == []
    assert conn.execute(text("SELECT registration_audited FROM run_data_master_keys")).scalar_one() is False
    monkeypatch.setattr(rdk, "_orgs", real)
    rdk.ensure_active_master_key(conn, keyring)
    (late,) = events(conn, "run_data.master_key_registered")
    assert late["target_id"] == active and late["details"]["late"] is True
    assert conn.execute(text("SELECT count(*) FROM identity_security_events WHERE org_id = 'org_rdk_second' "
                             "AND event_type = 'run_data.master_key_registered'")).scalar_one() == 1
    rdk.ensure_active_master_key(conn, keyring)                  # once, not at every boot
    assert len(events(conn, "run_data.master_key_registered")) == 1


def test_a_versioned_provider_registers_the_version_it_wrapped_with_no_phantom_key(world):
    conn, keyring, _, env = world
    env[kp.PROVIDER_ENV] = "gcp-kms"
    gcp = rdk.Keyring(environ=env, factory=keyring._factory)   # noqa: SLF001
    active = rdk.ensure_active_master_key(conn, gcp)
    assert active.endswith("/cryptoKeys/k/cryptoKeyVersions/3")
    _key(conn, gcp, scope="wfr_1")
    assert [k["status"] for k in rdk.status(conn, gcp)["master_keys"]] == ["active"]


def test_rows_under_an_aliases_old_key_stay_readable_after_a_restart_and_are_rewrapped(world):
    conn, keyring, _, env = world
    env.update({kp.PROVIDER_ENV: "aws-kms", "BOSS_RUN_DATA_AWS_KMS_KEY_ID": "alias/boss"})
    first = rdk.Keyring(environ=env, factory=keyring._factory)   # noqa: SLF001
    assert rdk.ensure_active_master_key(conn, first) == f"aws-kms:{ARN_A}"
    sealed = rdk.seal(_key(conn, first, scope="wfr_1"), b"old", table="t", column="c", row_id="r")
    kms = first.provider("aws-kms", "alias/boss")._client          # noqa: SLF001
    kms.aliases["alias/boss"] = ARN_B                              # retargeted in AWS
    rdk.forget()
    restarted = rdk.Keyring(environ=env, factory=keyring._factory)  # noqa: SLF001 — resolves to {B} only
    key = _key(conn, restarted, scope="wfr_1")                      # the registry's alias → A record
    assert rdk.open_sealed(key, sealed, table="t", column="c", row_id="r") == b"old"
    assert _key(conn, restarted, scope="wfr_2").master_key_id == f"aws-kms:{ARN_B}"   # pending B
    done = rdk.rewrap_all(_begin(conn), keyring=restarted)
    assert (done.rewrapped, done.failed, done.stalled) == (1, 0, None)
    assert rdk.status(conn, restarted)["active"] == f"aws-kms:{ARN_B}"
    assert rdk.retire_drained(conn) == [f"aws-kms:{ARN_A}"]


def test_a_rotation_holds_no_lock_while_it_asks_the_provider(s5_engine, tmp_path):  # noqa: F811
    """The canary runs before the registry is locked: a new run creates its data key while a
    rotation is waiting on the provider."""
    import threading

    env = {kp.KEYRING_DIR_ENV: str(tmp_path / "keys")}
    plain = rdk.Keyring(environ=env)
    started, release = threading.Event(), threading.Event()

    def factory(kind, ref, environ=None):
        inner = kp.build_provider(kind, ref, environ=environ)
        return _Gated(inner, started, release) if threading.current_thread().name == "rotator" else inner

    gated = rdk.Keyring(environ=env, factory=factory)
    with s5_engine.begin() as c:
        c.execute(text("DELETE FROM run_data_keys"))
        c.execute(text("DELETE FROM run_data_master_keys"))
    rdk.forget()
    try:
        with s5_engine.begin() as c:
            rdk.ensure_active_master_key(c, plain)
        errors: list[BaseException] = []

        def rotator():
            try:
                with s5_engine.begin() as r:
                    rdk.rotate(r, mint=True, keyring=gated)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=rotator, name="rotator")
        thread.start()
        assert started.wait(10)                                   # the rotation is in its canary
        with s5_engine.connect() as w:
            with w.begin():
                w.execute(text("SET LOCAL lock_timeout = '300ms'"))
                assert rdk.data_key(w, scope_kind="workflow_run", scope_id="wfr_during_" + os.urandom(4).hex(),
                                    project_id=PROJECT, keyring=plain) is not None
        release.set()
        thread.join(10)
        assert not errors
    finally:
        release.set()
        rdk.forget()
        with s5_engine.begin() as c:
            c.execute(text("DELETE FROM run_data_keys"))
            c.execute(text("DELETE FROM run_data_master_keys"))


def test_the_status_always_warns_when_the_keyring_is_backed_up_with_the_database(world, monkeypatch):
    conn, keyring, _, env = world
    rdk.ensure_active_master_key(conn, keyring)
    assert rdk.status(conn, keyring)["warnings"] == []
    monkeypatch.setattr(kp, "IDENTITY_VOLUME", str(Path(env[kp.KEYRING_DIR_ENV]).parent))
    assert rdk.status(conn, keyring)["warnings"] == ["keyring_stored_with_backups"]


class _Gated:
    """A file provider whose wrap waits, so a test can hold a writer mid-creation."""

    def __init__(self, inner, started, release):
        self._inner, self._started, self._release = inner, started, release
        self.kind, self.binds_aad = inner.kind, True

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def wrap(self, dek, aad):
        self._started.set()
        assert self._release.wait(10)
        return self._inner.wrap(dek, aad)


def test_a_key_is_never_retired_while_a_row_is_being_written_under_it(s5_engine, tmp_path):  # noqa: F811
    """Two connections, committed: a writer holds the active master row FOR SHARE while it
    wraps, so a rotation cannot mark that key retiring (and retire cannot drop it) until the
    writer's row is committed — then the re-wrap moves it, and only then does it retire."""
    import threading

    from sqlalchemy.exc import DBAPIError

    env = {kp.KEYRING_DIR_ENV: str(tmp_path / "keys")}
    plain = rdk.Keyring(environ=env)
    started, release = threading.Event(), threading.Event()
    gated = rdk.Keyring(environ=env, factory=lambda kind, ref, environ=None: _Gated(
        kp.build_provider(kind, ref, environ=environ), started, release))
    scope = "wfr_race_" + os.urandom(4).hex()
    with s5_engine.begin() as c:
        c.execute(text("DELETE FROM run_data_keys"))
        c.execute(text("DELETE FROM run_data_master_keys"))
    rdk.forget()
    try:
        with s5_engine.begin() as c:
            first = rdk.ensure_active_master_key(c, plain)
        errors: list[BaseException] = []

        def writer():
            try:
                with s5_engine.begin() as a:
                    rdk.data_key(a, scope_kind="workflow_run", scope_id=scope, project_id=PROJECT, keyring=gated)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=writer)
        thread.start()
        assert started.wait(10)
        with s5_engine.connect() as b:
            with b.begin():
                b.execute(text("SET LOCAL lock_timeout = '300ms'"))
                with pytest.raises(DBAPIError):
                    rdk.rotate(b, mint=True, keyring=plain)       # blocked by the writer's FOR SHARE
        release.set()
        thread.join(10)
        assert not errors
        with s5_engine.begin() as b:
            rdk.rotate(b, mint=True, keyring=plain)
        with s5_engine.begin() as b:
            assert rdk.retire_drained(b) == []                    # the writer's row needs the old key
        rdk.forget()
        assert rdk.rewrap_all(s5_engine.begin, keyring=plain).rewrapped == 1
        with s5_engine.begin() as b:
            assert rdk.retire_drained(b) == [first]
    finally:
        release.set()
        rdk.forget()
        with s5_engine.begin() as c:
            c.execute(text("DELETE FROM run_data_keys"))
            c.execute(text("DELETE FROM run_data_master_keys"))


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
