#!/usr/bin/env python3
"""Private recovery archive contract. Never print environment values or key material."""
from __future__ import annotations

import argparse
import base64
import functools
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

FORMAT = 1
ENCRYPTED_FORMAT = 2
REQUIRED = {'.env', 'source-commit', 'boss.dump', 'artifacts.tar', 'identity.tar'}
OPTIONAL = {'infisical.dump', 'repos.tar'}
ENCRYPTED_FILES = {'payload.tar.enc', 'source-commit'}
PLAINTEXT_SENSITIVE = {'.env', 'boss.dump', 'infisical.dump', 'artifacts.tar', 'identity.tar', 'repos.tar', 'master.key'}
BLOCKED = {'CLAUDE_CODE_OAUTH_TOKEN', 'CODEX_AUTH_JSON'}
# LOCAL-FIRST PROJECTS (BOSSAPP-915): the bare git repositories of local projects (and the GitHub
# mirrors) live in their own named volume. Until a project is published it is the ONLY copy of
# that project's code, so an archive of an install that declares the volume must carry it.
REPOS_TARGET = '/var/lib/boss/repos'

# Encrypted archive envelope (BOSSAPP-1530 / R20): authenticated encryption with key separation.
AEAD_MAGIC = b'BOSSENC1\n'
PBKDF2_ITERATIONS = 600_000
DEFAULT_KEY_FILENAME = 'operator.key'
SECRET_KEY_HINT = re.compile(r'(?:KEY|SECRET|TOKEN|PASSWORD|PASS|AUTH|CREDENTIAL|ENCRYPTION)', re.IGNORECASE)


def fail(message):
    raise ValueError(message)


def _on_windows():
    return os.name == 'nt'


@functools.lru_cache(maxsize=None)
def _windows_acl():
    """scripts/install/windows_acl.py, loaded by path (this file is also loaded by path)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('boss_windows_acl', Path(__file__).with_name('windows_acl.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def shared_mode(path):
    """Whether other users may read PATH. Windows has no POSIX mode bits (every file reports
    0o666), so there the file's NTFS ACL decides (windows_acl.shared: refused when other accounts
    are granted, or when it cannot be verified outside %USERPROFILE%)."""
    if _on_windows():
        return _windows_acl().shared(path)
    return bool(path.stat().st_mode & 0o077)


def private_file(path):
    if path.is_symlink() or not path.is_file() or shared_mode(path):
        fail(f'Expected a private regular file: {path.name}')


def _write_private_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f'.{path.name}.writing.{os.getpid()}'
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        if _on_windows():
            # mode 0o600 means nothing to NTFS: make the still-empty file owner-only first.
            os.close(fd)
            _windows_acl().secure(tmp)
            fd = os.open(tmp, os.O_WRONLY | os.O_TRUNC)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest() if hasattr(hashlib, 'file_digest') else stream_hash(stream)


def stream_hash(stream):
    result = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        result.update(block)
    return result.hexdigest()


def dotenv_session_value(value):
    """Decode supported single-line Compose dotenv values; ambiguous forms fail closed."""
    value = value.strip()
    if value.startswith("'"):
        match = re.fullmatch(r"'([^']*)'\s*(?:#.*)?", value)
        if not match:
            fail('Multiline or escaped single-quoted CLI session values require a reviewed backup.')
        return match[1]
    if value.startswith('"'):
        match = re.fullmatch(r'"((?:[^"\\]|\\.)*)"\s*(?:#.*)?', value)
        if not match:
            fail('Multiline or malformed quoted CLI session values require a reviewed backup.')
        value = re.sub(r'\\([nrt"\\])', lambda m: {'n': '\n', 'r': '\r', 't': '\t',
                                                     '"': '"', '\\': '\\'}[m[1]], match[1])
    else:
        value = re.split(r'\s+#', value, maxsplit=1)[0].strip()
    if '$' in value:
        fail('Interpolated CLI session values require a reviewed backup; automatic backup cannot safely resolve them.')
    return value


def session_values(value):
    """Check both dotenv quoting and nested Codex credential strings without logging them."""
    values = {value}
    if len(value) > 1 and value[0] == value[-1] and value[0] in ("'", '"'):
        values.add(value[1:-1])
    for candidate in tuple(values):
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        def visit(item):
            if isinstance(item, dict):
                for nested in item.values():
                    visit(nested)
            elif isinstance(item, list):
                for nested in item:
                    visit(nested)
            elif isinstance(item, str) and len(item) >= 20:
                values.add(item)
        visit(parsed)
    # PostgreSQL COPY escapes backslashes and control characters. JSON/SQL may also
    # serialize a credential rather than storing its raw bytes.
    for candidate in tuple(values):
        values.add(candidate.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t'))
        values.add(json.dumps(candidate)[1:-1])
    return sorted(value for value in values if value)


def scan(stream, secrets):
    overlap = max((len(secret) for secret in secrets), default=1) - 1
    previous = b''
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        data = previous + block
        if any(secret in data for secret in secrets):
            fail('Excluded CLI session material was found; archive refused without modifying durable data.')
        previous = data[-overlap:] if overlap else b''


def _normalize_tar_name(name: str) -> str:
    while name.startswith('./'):
        name = name[2:]
    return name


def archive_members(path, *, identity=False, secrets=()):
    seen = set()
    key_bytes = {}
    with tarfile.open(path, 'r:') as archive:
        for member in archive:
            name = _normalize_tar_name(member.name)
            if name in ('', '.') and member.isdir():
                continue
            pure = PurePosixPath(name)
            if pure.is_absolute() or '..' in pure.parts or name in seen or not (member.isdir() or member.isfile()):
                fail(f'Unsafe or duplicate archive member in {path.name}')
            seen.add(name)
            if identity and (member.mode & 0o077):
                fail('Identity archive contains a key or directory accessible to other users.')
            if member.isfile():
                stream = archive.extractfile(member)
                if stream is None:
                    fail(f'Unreadable archive member in {path.name}')
                with stream:
                    if identity:
                        if member.size > 1024 * 1024:
                            fail('Unexpected large identity file.')
                        key_bytes[name] = stream.read()
                        if any(secret in key_bytes[name] for secret in secrets):
                            fail('Excluded CLI session material in identity archive.')
                    else:
                        scan(stream, secrets)
    return key_bytes


def repo_inventory(path):
    """The bare repositories inside a repos archive: every `<...>.git` directory with a HEAD file."""
    found = set()
    with tarfile.open(path, 'r:') as archive:
        for member in archive:
            name = _normalize_tar_name(member.name)
            pure = PurePosixPath(name)
            if member.isfile() and pure.name == 'HEAD' and pure.parent.name.endswith('.git'):
                found.add(str(pure.parent))
    return sorted(found)


def _validate_master_key_bytes(raw: bytes | None, state: dict) -> str | None:
    kcvs = state.get('kcvs', [])
    if not isinstance(kcvs, list) or any(not re.fullmatch(r'[0-9a-f]{32}', k) for k in kcvs):
        fail('Invalid database identity metadata.')
    if raw is None:
        if kcvs or state.get('items', 0):
            fail('Identity master key missing for a populated database.')
        return None
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except ValueError:
        fail('Invalid identity master key encoding.')
    if len(key) != 32:
        fail('Invalid identity master key length.')
    kcv = hmac.new(key, b'BOSS-VAULT-KCV-v1', hashlib.sha256).digest()[:16].hex()
    if (kcvs or state.get('items', 0)) and kcv not in kcvs:
        fail('Identity master key does not match the database snapshot.')
    return kcv


def key_check(root, metadata, *, secrets=()):
    keys = archive_members(root / 'identity.tar', identity=True, secrets=secrets)
    name = metadata['master_key_relative']
    raw = keys.get(name)
    return _validate_master_key_bytes(raw, metadata['identity_state'])


# ---- encryption, key separation and S3 SSE (BOSSAPP-1530 / R20) ----------------------------

def key_fingerprint(key: bytes) -> str:
    return hashlib.sha256(b'BOSS-BACKUP-KEYID-v1:' + key).hexdigest()[:16]


def ensure_key_file(key_dir: Path, *, forbidden_root: Path | None = None) -> Path:
    """Return a private 0600 32-byte operator keyfile outside the backup archive."""
    if forbidden_root is not None and _is_within(key_dir, forbidden_root):
        fail('Backup key directory must be outside the backup archive directory.')
    if key_dir.is_symlink():
        fail('Backup key directory must not be a symlink.')
    key_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(key_dir, 0o700)
    key_file = key_dir / DEFAULT_KEY_FILENAME
    if forbidden_root is not None and _is_within(key_file, forbidden_root):
        fail('Backup operator keyfile must be outside the backup archive directory.')
    if key_file.exists():
        private_file(key_file)
        load_key_bytes(key_file)
        return key_file
    encoded = base64.b64encode(os.urandom(32)) + b'\n'
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    if _on_windows():
        # Owner-only NTFS ACL on the still-empty file before the key is written. A file it
        # could not secure is removed, so a later run never finds an empty, shared key file.
        os.close(fd)
        try:
            _windows_acl().secure(key_file)
        except BaseException:
            key_file.unlink(missing_ok=True)
            raise
        fd = os.open(key_file, os.O_WRONLY | os.O_TRUNC)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(encoded)
    os.chmod(key_file, 0o600)
    return key_file


def load_key_bytes(key_file: Path) -> bytes:
    private_file(key_file)
    raw = key_file.read_bytes()
    if len(raw) == 32:
        return raw
    try:
        decoded = base64.b64decode(raw.strip(), validate=True)
    except ValueError:
        fail('Invalid backup encryption key encoding.')
    if len(decoded) != 32:
        fail('Backup encryption key must be 32 bytes (raw or base64).')
    return decoded


def _openssl_ctr(data: bytes, *, enc_key: bytes, salt_hex: str, iterations: int, decrypt: bool) -> bytes:
    openssl = shutil.which('openssl')
    if not openssl:
        fail('Neither Python cryptography nor openssl is available for backup encryption.')
    env = {k: v for k, v in os.environ.items() if k != '_BOSS_OSSL_KEY'}
    env['_BOSS_OSSL_KEY'] = base64.b64encode(enc_key).decode('ascii')
    cmd = [openssl, 'enc', '-aes-256-ctr', '-pbkdf2', '-iter', str(iterations), '-S', salt_hex,
           '-pass', 'env:_BOSS_OSSL_KEY']
    if decrypt:
        cmd.insert(2, '-d')
    done = subprocess.run(cmd, input=data, capture_output=True, env=env, check=False)
    if done.returncode != 0:
        fail('OpenSSL backup encryption/decryption failed.')
    return done.stdout


def encrypt_bytes_aead(
    plaintext: bytes,
    *,
    key: bytes | None = None,
    passphrase: str | None = None,
    purpose: str = 'backup-payload',
) -> tuple[bytes, dict]:
    """Authenticated encryption (AES-256-GCM via cryptography; OpenSSL CTR+HMAC fallback)."""
    if passphrase is not None and key is None:
        if not passphrase:
            fail('Backup encryption passphrase must not be empty.')
        salt = os.urandom(16)
        derived_key = hashlib.pbkdf2_hmac('sha256', passphrase.encode('utf-8'), salt, PBKDF2_ITERATIONS, dklen=32)
        kdf_info = {
            'kdf': 'pbkdf2-hmac-sha256',
            'iterations': PBKDF2_ITERATIONS,
            'salt': base64.b64encode(salt).decode('ascii'),
        }
    elif key is not None:
        if len(key) != 32:
            fail('Backup encryption key must be 32 bytes.')
        derived_key = key
        kdf_info = {'kdf': 'raw'}
    else:
        fail('An encryption key or passphrase is required.')

    kid = key_fingerprint(derived_key)
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        AESGCM = None

    if AESGCM is not None:
        nonce = os.urandom(12)
        header = {
            'v': 1,
            'alg': 'aes-256-gcm',
            'purpose': purpose,
            'nonce': base64.b64encode(nonce).decode('ascii'),
            'key_id': kid,
            **kdf_info,
        }
        header_bytes = json.dumps(header, sort_keys=True, separators=(',', ':')).encode('utf-8')
        aad = AEAD_MAGIC + header_bytes
        ciphertext = AESGCM(derived_key).encrypt(nonce, plaintext, aad)
        envelope = AEAD_MAGIC + len(header_bytes).to_bytes(4, 'big') + header_bytes + ciphertext
        return envelope, {'method': 'aead', 'algorithm': 'aes-256-gcm', 'kdf': header['kdf'], 'key_id': kid}

    salt_hex = os.urandom(8).hex()
    ossl_iter = 10_000
    header = {
        'v': 1,
        'alg': 'aes-256-ctr-hmac-sha256',
        'purpose': purpose,
        'ossl_salt': salt_hex,
        'ossl_iter': ossl_iter,
        'key_id': kid,
        **kdf_info,
    }
    header_bytes = json.dumps(header, sort_keys=True, separators=(',', ':')).encode('utf-8')
    enc_key = hmac.new(derived_key, b'BOSSENC1-ENC:' + header_bytes, hashlib.sha256).digest()
    mac_key = hmac.new(derived_key, b'BOSSENC1-MAC:' + header_bytes, hashlib.sha256).digest()
    ciphertext = _openssl_ctr(plaintext, enc_key=enc_key, salt_hex=salt_hex, iterations=ossl_iter, decrypt=False)
    tag = hmac.new(mac_key, AEAD_MAGIC + header_bytes + ciphertext, hashlib.sha256).digest()
    envelope = AEAD_MAGIC + len(header_bytes).to_bytes(4, 'big') + header_bytes + ciphertext + tag
    return envelope, {'method': 'aead', 'algorithm': 'aes-256-ctr-hmac-sha256', 'kdf': header['kdf'], 'key_id': kid}


def decrypt_bytes_aead(
    blob: bytes,
    *,
    key: bytes | None = None,
    passphrase: str | None = None,
    expected_purpose: str | None = None,
) -> bytes:
    if not blob.startswith(AEAD_MAGIC) or len(blob) < len(AEAD_MAGIC) + 4:
        fail('Invalid encrypted backup envelope.')
    offset = len(AEAD_MAGIC)
    header_len = int.from_bytes(blob[offset:offset + 4], 'big')
    offset += 4
    if header_len <= 0 or offset + header_len > len(blob):
        fail('Corrupt encrypted backup header.')
    header_bytes = blob[offset:offset + header_len]
    body = blob[offset + header_len:]
    try:
        header = json.loads(header_bytes.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        fail('Corrupt encrypted backup header JSON.')
    if not isinstance(header, dict) or header.get('v') != 1:
        fail('Unsupported encrypted backup envelope version.')
    if expected_purpose is not None and header.get('purpose') != expected_purpose:
        fail('Encrypted backup envelope purpose mismatch.')

    kdf = header.get('kdf')
    if kdf == 'pbkdf2-hmac-sha256':
        if not passphrase:
            fail('A backup passphrase (BOSS_BACKUP_PASSPHRASE) is required to decrypt this archive.')
        try:
            salt = base64.b64decode(header['salt'], validate=True)
            iterations = int(header['iterations'])
        except (KeyError, ValueError, TypeError):
            fail('Invalid KDF parameters in encrypted backup header.')
        derived_key = hashlib.pbkdf2_hmac('sha256', passphrase.encode('utf-8'), salt, iterations, dklen=32)
    elif kdf == 'raw':
        if key is None or len(key) != 32:
            fail('A 32-byte operator keyfile (--key-file / BOSS_BACKUP_KEY_FILE) is required to decrypt this archive.')
        derived_key = key
    else:
        fail('Unsupported key derivation mode in encrypted backup.')

    expected_kid = str(header.get('key_id') or '')
    if not expected_kid or not hmac.compare_digest(key_fingerprint(derived_key), expected_kid):
        fail('Backup decryption refused: wrong operator key or passphrase.')

    alg = header.get('alg')
    if alg == 'aes-256-gcm':
        try:
            from cryptography.exceptions import InvalidTag
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError:
            fail('Python cryptography is required to decrypt AES-256-GCM backup archives.')
        try:
            nonce = base64.b64decode(header['nonce'], validate=True)
            return AESGCM(derived_key).decrypt(nonce, body, AEAD_MAGIC + header_bytes)
        except (InvalidTag, ValueError, KeyError):
            fail('Backup decryption failed: ciphertext tampered or wrong key.')
    elif alg == 'aes-256-ctr-hmac-sha256':
        if len(body) < 32:
            fail('Truncated encrypted backup ciphertext.')
        ciphertext, tag = body[:-32], body[-32:]
        enc_key = hmac.new(derived_key, b'BOSSENC1-ENC:' + header_bytes, hashlib.sha256).digest()
        mac_key = hmac.new(derived_key, b'BOSSENC1-MAC:' + header_bytes, hashlib.sha256).digest()
        expected_tag = hmac.new(mac_key, AEAD_MAGIC + header_bytes + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            fail('Backup decryption failed: authentication tag mismatch or wrong key.')
        salt_hex = str(header.get('ossl_salt') or '')
        if not re.fullmatch(r'[0-9a-f]{16}', salt_hex):
            fail('Invalid cipher salt in encrypted backup header.')
        iterations = int(header.get('ossl_iter') or 10_000)
        return _openssl_ctr(ciphertext, enc_key=enc_key, salt_hex=salt_hex, iterations=iterations, decrypt=True)
    fail('Unsupported cipher in encrypted backup.')


def _encrypt_file_age(src: Path, dst: Path, recipients: list[str]) -> dict:
    age = shutil.which('age')
    if not age:
        fail('age encryption was requested, but the age binary is not installed.')
    if not recipients:
        fail('At least one age recipient is required.')
    cmd = [age]
    for recipient in recipients:
        cmd.extend(['-r', recipient])
    tmp = dst.parent / f'.{dst.name}.writing.{os.getpid()}'
    cmd.extend(['-o', str(tmp), str(src)])
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            fail('age encryption failed.')
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return {'method': 'age', 'algorithm': 'age', 'recipients': list(recipients)}


def _decrypt_file_age(src: Path, dst: Path, identity: Path | None) -> None:
    age = shutil.which('age')
    if not age:
        fail('age decryption is required, but the age binary is not installed.')
    if identity is None:
        fail('An age identity file (--age-identity / BOSS_BACKUP_AGE_IDENTITY) is required to decrypt this archive.')
    private_file(identity)
    tmp = dst.parent / f'.{dst.name}.writing.{os.getpid()}'
    cmd = [age, '-d', '-i', str(identity), '-o', str(tmp), str(src)]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            fail('age decryption failed: wrong identity or tampered archive.')
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _encrypt_file_gpg(src: Path, dst: Path, recipient: str) -> dict:
    gpg = shutil.which('gpg')
    if not gpg:
        fail('GPG encryption was requested, but the gpg binary is not installed.')
    if not recipient:
        fail('A GPG recipient is required.')
    tmp = dst.parent / f'.{dst.name}.writing.{os.getpid()}'
    cmd = [gpg, '--batch', '--yes', '--trust-model', 'always', '--encrypt',
           '--recipient', recipient, '--output', str(tmp), str(src)]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            fail('GPG encryption failed.')
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return {'method': 'gpg', 'algorithm': 'openpgp', 'recipient': recipient}


def _decrypt_file_gpg(src: Path, dst: Path, passphrase: str | None = None) -> None:
    gpg = shutil.which('gpg')
    if not gpg:
        fail('GPG decryption is required, but the gpg binary is not installed.')
    tmp = dst.parent / f'.{dst.name}.writing.{os.getpid()}'
    cmd = [gpg, '--batch', '--yes', '--decrypt', '--output', str(tmp)]
    stdin_bytes: bytes | None = None
    if passphrase:
        cmd.extend(['--pinentry-mode', 'loopback', '--passphrase-fd', '0'])
        stdin_bytes = passphrase.encode('utf-8')
    cmd.append(str(src))
    try:
        done = subprocess.run(cmd, input=stdin_bytes, capture_output=True, check=False)
        if done.returncode != 0:
            fail('GPG decryption failed: wrong key or tampered archive.')
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _encrypt_file(
    src: Path,
    dst: Path,
    *,
    method: str,
    age_recipients: list[str] | None = None,
    gpg_recipient: str | None = None,
    key_bytes: bytes | None = None,
    passphrase: str | None = None,
    purpose: str = 'backup-payload',
) -> dict:
    if method == 'age':
        return _encrypt_file_age(src, dst, age_recipients or [])
    if method == 'gpg':
        return _encrypt_file_gpg(src, dst, gpg_recipient or '')
    if method == 'aead':
        envelope, meta = encrypt_bytes_aead(src.read_bytes(), key=key_bytes, passphrase=passphrase, purpose=purpose)
        _write_private_bytes(dst, envelope)
        return meta
    fail(f'Unsupported encryption method: {method}')


def _decrypt_file(
    src: Path,
    dst: Path,
    *,
    method: str,
    age_identity: Path | None = None,
    key_bytes: bytes | None = None,
    passphrase: str | None = None,
    expected_purpose: str | None = None,
) -> None:
    if method == 'age':
        _decrypt_file_age(src, dst, age_identity)
        return
    if method == 'gpg':
        _decrypt_file_gpg(src, dst, passphrase=passphrase)
        return
    if method == 'aead':
        plaintext = decrypt_bytes_aead(
            src.read_bytes(),
            key=key_bytes,
            passphrase=passphrase,
            expected_purpose=expected_purpose,
        )
        _write_private_bytes(dst, plaintext)
        return
    fail(f'Unsupported encryption method: {method}')


def split_identity_tar(identity_tar: Path, master_key_relative: str) -> bytes | None:
    """Remove master.key from identity.tar in place and return its raw bytes (or None)."""
    master_key_bytes: bytes | None = None
    buf = io.BytesIO()
    seen = set()
    with tarfile.open(identity_tar, 'r:') as src_archive, tarfile.open(fileobj=buf, mode='w') as dst_archive:
        for member in src_archive:
            name = _normalize_tar_name(member.name)
            if name in ('', '.') and member.isdir():
                continue
            pure = PurePosixPath(name)
            if pure.is_absolute() or '..' in pure.parts or name in seen or not (member.isdir() or member.isfile()):
                fail(f'Unsafe or duplicate archive member in {identity_tar.name}')
            seen.add(name)
            if member.mode & 0o077:
                fail('Identity archive contains a key or directory accessible to other users.')
            if member.isfile():
                stream = src_archive.extractfile(member)
                if stream is None:
                    fail(f'Unreadable archive member in {identity_tar.name}')
                with stream:
                    content = stream.read()
                if name == master_key_relative:
                    master_key_bytes = content
                    continue
                item = tarfile.TarInfo(name)
                item.mode = member.mode
                item.size = len(content)
                item.mtime = member.mtime
                dst_archive.addfile(item, io.BytesIO(content))
            else:
                item = tarfile.TarInfo(name)
                item.type = tarfile.DIRTYPE
                item.mode = member.mode
                item.mtime = member.mtime
                dst_archive.addfile(item)
    _write_private_bytes(identity_tar, buf.getvalue())
    return master_key_bytes


def merge_master_key_into_identity_tar(identity_tar: Path, master_key_relative: str, master_key_bytes: bytes) -> None:
    """Re-inject separately stored master.key into staged identity.tar during restore."""
    buf = io.BytesIO()
    existing_dirs = set()
    with tarfile.open(identity_tar, 'r:') as src_archive, tarfile.open(fileobj=buf, mode='w') as dst_archive:
        for member in src_archive:
            name = _normalize_tar_name(member.name)
            if name in ('', '.') and member.isdir():
                continue
            if name == master_key_relative:
                fail('Encrypted data archive unexpectedly already contains master.key.')
            if member.isdir():
                existing_dirs.add(name.rstrip('/'))
                item = tarfile.TarInfo(name)
                item.type = tarfile.DIRTYPE
                item.mode = member.mode
                item.mtime = member.mtime
                dst_archive.addfile(item)
            elif member.isfile():
                stream = src_archive.extractfile(member)
                if stream is None:
                    fail(f'Unreadable archive member in {identity_tar.name}')
                with stream:
                    content = stream.read()
                item = tarfile.TarInfo(name)
                item.mode = member.mode
                item.size = len(content)
                item.mtime = member.mtime
                dst_archive.addfile(item, io.BytesIO(content))
        parts = PurePosixPath(master_key_relative).parts
        for idx in range(1, len(parts)):
            parent = str(PurePosixPath(*parts[:idx]))
            if parent not in existing_dirs:
                dir_info = tarfile.TarInfo(parent)
                dir_info.type = tarfile.DIRTYPE
                dir_info.mode = 0o700
                dst_archive.addfile(dir_info)
                existing_dirs.add(parent)
        key_info = tarfile.TarInfo(master_key_relative)
        key_info.mode = 0o600
        key_info.size = len(master_key_bytes)
        dst_archive.addfile(key_info, io.BytesIO(master_key_bytes))
    _write_private_bytes(identity_tar, buf.getvalue())


def _collect_env_secrets(env_path: Path) -> list[str]:
    """Collect sensitive values from .env so we can assert none leak into manifest metadata."""
    secrets: list[str] = []
    if not env_path.is_file():
        return secrets
    for line in env_path.read_text(encoding='utf-8', errors='replace').splitlines():
        match = re.match(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$', line)
        if not match:
            continue
        key_name, raw_val = match[1], match[2].strip()
        if not raw_val:
            continue
        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ("'", '"'):
            raw_val = raw_val[1:-1]
        if len(raw_val) >= 8 and SECRET_KEY_HINT.search(key_name):
            secrets.append(raw_val)
    return secrets


def _assert_no_secrets_in_text(text: str, secrets: list[str], label: str) -> None:
    for secret in secrets:
        if secret and secret in text:
            fail(f'Secret value leaked into {label}; archive refused.')


def _pack_payload_tar(root: Path, names: list[str], out_path: Path) -> None:
    with tarfile.open(out_path, 'w') as archive:
        for name in names:
            src = root / name
            private_file(src)
            info = tarfile.TarInfo(name)
            info.size = src.stat().st_size
            info.mode = 0o600
            with src.open('rb') as stream:
                archive.addfile(info, stream)
    os.chmod(out_path, 0o600)


def _unpack_payload_tar(tar_path: Path, dest: Path, expected_files: dict[str, str]) -> None:
    seen = set()
    with tarfile.open(tar_path, 'r:') as archive:
        for member in archive:
            name = _normalize_tar_name(member.name)
            if name in ('', '.') and member.isdir():
                continue
            pure = PurePosixPath(name)
            if pure.is_absolute() or '..' in pure.parts or len(pure.parts) != 1 or name in seen or not member.isfile():
                fail(f'Unsafe or unsupported member in encrypted payload: {name}')
            if name not in expected_files:
                fail(f'Unexpected file in encrypted payload: {name}')
            seen.add(name)
            stream = archive.extractfile(member)
            if stream is None:
                fail(f'Unreadable member in encrypted payload: {name}')
            out = dest / name
            with stream:
                data = stream.read()
            _write_private_bytes(out, data)
            if not out.stat().st_size or digest(out) != expected_files[name]:
                fail(f'Decrypted archive checksum mismatch: {name}')
    if seen != set(expected_files):
        fail('Encrypted payload is missing expected archive members.')


def s3_upload_command(
    source: Path,
    s3_uri: str,
    *,
    kms_key_id: str | None = None,
    endpoint_url: str | None = None,
) -> list[str]:
    """Build an `aws s3 cp` command that ALWAYS sets Server-Side Encryption (SSE)."""
    uri = str(s3_uri or '').strip()
    if not uri.startswith('s3://') or len(uri) <= len('s3://'):
        fail('S3 upload destination must be an s3://bucket/prefix URI.')
    cmd = ['aws', 's3', 'cp', str(source), uri]
    kms = str(kms_key_id or '').strip()
    if kms:
        cmd.extend(['--sse', 'aws:kms', '--sse-kms-key-id', kms])
    else:
        cmd.extend(['--sse', 'AES256'])
    endpoint = str(endpoint_url or '').strip()
    if endpoint:
        cmd.extend(['--endpoint-url', endpoint])
    return cmd


def upload_backup_s3(
    root: Path,
    s3_uri: str,
    *,
    kms_key_id: str | None = None,
    endpoint_url: str | None = None,
    runner=subprocess.run,
) -> list[str]:
    """Upload ONLY encrypted backup archive artifacts (never keys) to S3 with mandatory SSE."""
    manifest = validate(root)
    if manifest.get('format') != ENCRYPTED_FORMAT or manifest.get('encrypted') is not True:
        fail('Refusing to upload an unencrypted backup archive to S3.')
    base = s3_uri.rstrip('/') + '/' + root.name
    uploaded: list[str] = []
    for filename in ('payload.tar.enc', 'manifest.json', 'source-commit'):
        src = root / filename
        dst = f'{base}/{filename}'
        cmd = s3_upload_command(src, dst, kms_key_id=kms_key_id, endpoint_url=endpoint_url)
        done = runner(cmd, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            fail(f'S3 upload failed for {filename}.')
        uploaded.append(dst)
    return uploaded


def _validate_common_metadata(root: Path, manifest: dict) -> None:
    state = manifest.get('identity_state')
    if not isinstance(state, dict) or not isinstance(state.get('items'), int) or state['items'] < 0:
        fail('Invalid database identity metadata.')
    source = (root / 'source-commit').read_text().strip()
    if not re.fullmatch(r'[0-9a-f]{40}', source) or manifest.get('source_commit') != source:
        fail('Invalid or mismatched source revision.')
    for name in ('db_image_id', 'api_image_id'):
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', manifest.get(name, '')):
            fail('Archive is missing an immutable local image identity.')
    path = manifest.get('master_key_relative', '')
    if not path or PurePosixPath(path).is_absolute() or '..' in PurePosixPath(path).parts:
        fail('Invalid master-key path.')


def validate(root, manifest=None):
    root = Path(root)
    if root.is_symlink() or not root.is_dir() or shared_mode(root):
        fail('Backup directory must be private and must not be a symlink.')
    if manifest is None:
        private_file(root / 'manifest.json')
        manifest = json.loads((root / 'manifest.json').read_text())
    fmt = manifest.get('format')
    if fmt not in (FORMAT, ENCRYPTED_FORMAT) or manifest.get('complete') is not True:
        fail('Incomplete or legacy archive; preserve original data and use a reviewed recovery plan.')
    files = manifest.get('files', {})
    if not isinstance(files, dict):
        fail('Invalid archive file inventory.')

    if fmt == FORMAT:
        if not REQUIRED <= set(files) or set(files) - REQUIRED - OPTIONAL:
            fail('Archive manifest has missing or unsupported files.')
        if manifest.get('repos_volume') and 'repos.tar' not in files:
            fail('The install keeps local repositories, but the archive has no repos.tar.')
        for name, checksum in files.items():
            path = root / name
            private_file(path)
            if not path.stat().st_size or digest(path) != checksum:
                fail(f'Archive checksum mismatch: {name}')
        _validate_common_metadata(root, manifest)
        archive_members(root / 'artifacts.tar')
        if 'repos.tar' in files:
            archive_members(root / 'repos.tar')
            if repo_inventory(root / 'repos.tar') != manifest.get('repositories'):
                fail('The repositories in repos.tar differ from the manifest.')
        if key_check(root, manifest) != manifest.get('key_check_value'):
            fail('Archive key check value mismatch.')
        return manifest

    # Format 2: encrypted archive with master.key kept apart from data.
    if manifest.get('encrypted') is not True:
        fail('Format 2 archive must declare encrypted=true.')
    encryption = manifest.get('encryption')
    if not isinstance(encryption, dict) or encryption.get('method') not in ('age', 'gpg', 'aead'):
        fail('Invalid encryption metadata in manifest.')
    if manifest.get('master_key_included') is not False:
        fail('Encrypted archive must keep master.key separate from data (master_key_included=false).')
    escrow = manifest.get('master_key_escrow')
    if not isinstance(escrow, dict) or escrow.get('included') is not False or escrow.get('mode') not in (
        'separate_wrapped', 'external', 'absent'
    ):
        fail('Invalid master-key escrow metadata in manifest.')
    if set(files) != ENCRYPTED_FILES:
        fail('Encrypted archive manifest must list exactly payload.tar.enc and source-commit.')
    for forbidden in PLAINTEXT_SENSITIVE:
        if (root / forbidden).exists() or (root / forbidden).is_symlink():
            fail(f'Plaintext sensitive file present in encrypted backup directory: {forbidden}')
    inner_files = manifest.get('inner_files')
    if not isinstance(inner_files, dict) or not REQUIRED <= set(inner_files) or set(inner_files) - REQUIRED - OPTIONAL:
        fail('Encrypted archive inner_files inventory is missing or unsupported.')
    if manifest.get('repos_volume') and 'repos.tar' not in inner_files:
        fail('The install keeps local repositories, but the archive has no repos.tar.')
    for name, checksum in files.items():
        path = root / name
        private_file(path)
        if not path.stat().st_size or digest(path) != checksum:
            fail(f'Archive checksum mismatch: {name}')
    _validate_common_metadata(root, manifest)
    kcv = manifest.get('key_check_value')
    state = manifest['identity_state']
    if (state.get('kcvs') or state.get('items', 0)) and not (isinstance(kcv, str) and re.fullmatch(r'[0-9a-f]{32}', kcv)):
        fail('Encrypted archive is missing a valid key check value for a populated vault.')
    return manifest


def extract_encrypted(
    root: Path,
    dest: Path,
    *,
    key_file: Path | None = None,
    key_dir: Path | None = None,
    passphrase: str | None = None,
    age_identity: Path | None = None,
    master_key_escrow: Path | None = None,
    master_key_file: Path | None = None,
    master_key_wrap_key: Path | None = None,
    master_key_age_identity: Path | None = None,
    include_master_key: bool = True,
) -> dict:
    """Decrypt and validate a Format 2 archive into a private staging directory for restore."""
    manifest = validate(root)
    if manifest.get('format') != ENCRYPTED_FORMAT:
        fail('Archive is not an encrypted Format 2 backup.')
    if dest.is_symlink():
        fail('Restore staging directory must not be a symlink.')
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(dest, 0o700)

    enc = manifest['encryption']
    method = enc['method']
    key_bytes: bytes | None = None
    if method == 'aead' and enc.get('kdf', 'raw') == 'raw':
        resolved_key = key_file
        if resolved_key is None:
            env_kf = os.environ.get('BOSS_BACKUP_KEY_FILE', '').strip()
            if env_kf:
                resolved_key = Path(env_kf)
            elif key_dir is not None and (key_dir / DEFAULT_KEY_FILENAME).is_file():
                resolved_key = key_dir / DEFAULT_KEY_FILENAME
            else:
                default_dir = Path(os.environ.get('BOSS_BACKUP_KEY_DIR') or (Path.home() / '.boss-backup-keys'))
                if (default_dir / DEFAULT_KEY_FILENAME).is_file():
                    resolved_key = default_dir / DEFAULT_KEY_FILENAME
        if resolved_key is None:
            fail('Operator keyfile (--key-file / BOSS_BACKUP_KEY_FILE) is required to decrypt this backup.')
        key_bytes = load_key_bytes(resolved_key)
    resolved_passphrase = passphrase if passphrase is not None else os.environ.get('BOSS_BACKUP_PASSPHRASE')
    resolved_age_id = age_identity
    if method == 'age' and resolved_age_id is None:
        env_age = os.environ.get('BOSS_BACKUP_AGE_IDENTITY', '').strip()
        if env_age:
            resolved_age_id = Path(env_age)

    payload_tar = dest / '.payload.tar.tmp'
    try:
        _decrypt_file(
            root / 'payload.tar.enc',
            payload_tar,
            method=method,
            age_identity=resolved_age_id,
            key_bytes=key_bytes,
            passphrase=resolved_passphrase,
            expected_purpose='backup-payload',
        )
        _unpack_payload_tar(payload_tar, dest, manifest['inner_files'])
    finally:
        payload_tar.unlink(missing_ok=True)

    # Confirm the data payload did not smuggle master.key and verify inner archives.
    inner_keys = archive_members(dest / 'identity.tar', identity=True)
    if manifest['master_key_relative'] in inner_keys:
        fail('Encrypted data archive unexpectedly contains master.key.')
    archive_members(dest / 'artifacts.tar')
    if 'repos.tar' in manifest['inner_files']:
        archive_members(dest / 'repos.tar')
        if repo_inventory(dest / 'repos.tar') != manifest.get('repositories'):
            fail('The repositories in repos.tar differ from the manifest.')

    # Reconstitute master.key from separate wrapped escrow or external master.key file.
    if include_master_key:
        escrow_meta = manifest['master_key_escrow']
        mode = escrow_meta['mode']
        mk_bytes: bytes | None = None
        explicit_mk_file = master_key_file
        if explicit_mk_file is None and os.environ.get('BOSS_BACKUP_MASTER_KEY_FILE', '').strip():
            explicit_mk_file = Path(os.environ['BOSS_BACKUP_MASTER_KEY_FILE'].strip())
        explicit_escrow = master_key_escrow
        if explicit_escrow is None and os.environ.get('BOSS_BACKUP_MASTER_KEY_ESCROW', '').strip():
            explicit_escrow = Path(os.environ['BOSS_BACKUP_MASTER_KEY_ESCROW'].strip())

        if explicit_mk_file is not None:
            private_file(explicit_mk_file)
            mk_bytes = explicit_mk_file.read_bytes()
        elif mode == 'separate_wrapped' or explicit_escrow is not None:
            escrow_path = explicit_escrow
            if escrow_path is None and escrow_meta.get('path'):
                candidate = Path(escrow_meta['path'])
                if candidate.is_file():
                    escrow_path = candidate
            if escrow_path is None and escrow_meta.get('filename'):
                search_dir = key_dir or Path(os.environ.get('BOSS_BACKUP_KEY_DIR') or (Path.home() / '.boss-backup-keys'))
                candidate = search_dir / escrow_meta['filename']
                if candidate.is_file():
                    escrow_path = candidate
            if escrow_path is None or not escrow_path.exists():
                fail('Separate master.key escrow file is missing; pass --master-key-escrow or --master-key-file.')
            private_file(escrow_path)
            recorded_sha = escrow_meta.get('sha256')
            if recorded_sha and digest(escrow_path) != recorded_sha:
                fail('Master-key escrow checksum mismatch.')
            escrow_method = escrow_meta.get('encryption_method') or method
            wrap_key_bytes = key_bytes
            if escrow_method == 'aead':
                wrap_path = master_key_wrap_key
                if wrap_path is None and os.environ.get('BOSS_BACKUP_MASTER_KEY_WRAP_KEY_FILE', '').strip():
                    wrap_path = Path(os.environ['BOSS_BACKUP_MASTER_KEY_WRAP_KEY_FILE'].strip())
                if wrap_path is not None:
                    wrap_key_bytes = load_key_bytes(wrap_path)
            wrap_age_id = master_key_age_identity or resolved_age_id
            if escrow_method == 'age' and master_key_age_identity is None and os.environ.get('BOSS_BACKUP_MASTER_KEY_AGE_IDENTITY', '').strip():
                wrap_age_id = Path(os.environ['BOSS_BACKUP_MASTER_KEY_AGE_IDENTITY'].strip())
            mk_tmp = dest / '.master.key.tmp'
            try:
                _decrypt_file(
                    escrow_path,
                    mk_tmp,
                    method=escrow_method,
                    age_identity=wrap_age_id,
                    key_bytes=wrap_key_bytes,
                    passphrase=resolved_passphrase,
                    expected_purpose='master-key-escrow',
                )
                mk_bytes = mk_tmp.read_bytes()
            finally:
                mk_tmp.unlink(missing_ok=True)
        elif mode == 'external':
            if manifest['identity_state'].get('items', 0) or manifest['identity_state'].get('kcvs'):
                fail('Backup excluded master.key; provide --master-key-file for restore.')

        if mk_bytes is not None:
            kcv = _validate_master_key_bytes(mk_bytes, manifest['identity_state'])
            if kcv != manifest.get('key_check_value'):
                fail('Restored master.key does not match the archive key check value.')
            merge_master_key_into_identity_tar(dest / 'identity.tar', manifest['master_key_relative'], mk_bytes)
        else:
            if _validate_master_key_bytes(None, manifest['identity_state']) != manifest.get('key_check_value'):
                fail('Master key is required to restore this backup.')

    staged_files = {name: digest(dest / name) for name in sorted(manifest['inner_files'])}
    staged_manifest = {
        **manifest,
        'format': FORMAT,
        'files': staged_files,
    }
    staged_manifest.pop('inner_files', None)
    staged_manifest.pop('encrypted', None)
    staged_manifest.pop('encryption', None)
    staged_manifest.pop('master_key_included', None)
    staged_manifest.pop('master_key_escrow', None)
    _write_private_bytes(dest / 'manifest.json', (json.dumps(staged_manifest, indent=2) + '\n').encode('utf-8'))
    if include_master_key:
        validate(dest, staged_manifest)
    return staged_manifest


def layout(config):
    result = {}
    services = config['services']
    for service, target, name in [('db', '/var/lib/postgresql/data', 'db_volume'),
                                  ('api', '/var/lib/boss/identity', 'identity_volume'),
                                  ('api', '/var/lib/boss/artifacts', 'artifacts_volume')]:
        mounts = [v for v in services[service].get('volumes', []) if v.get('target') == target]
        if len(mounts) != 1 or mounts[0].get('type') != 'volume':
            fail(f'Automatic recovery requires a named volume at {target}.')
        volume = config['volumes'][mounts[0]['source']]
        if volume.get('external'):
            fail('Automatic recovery refuses external volumes.')
        result[name] = volume['name']
    # Optional: an install from before local-first projects declares no repos volume.
    mounts = [v for v in services['api'].get('volumes', []) if v.get('target') == REPOS_TARGET]
    if mounts:
        if len(mounts) != 1 or mounts[0].get('type') != 'volume':
            fail(f'Automatic recovery requires a named volume at {REPOS_TARGET}.')
        volume = config['volumes'][mounts[0]['source']]
        if volume.get('external'):
            fail('Automatic recovery refuses external volumes.')
        result['repos_volume'] = volume['name']
    key_path = (services['api'].get('environment') or {}).get('BOSS_MASTER_KEY_FILE') or '/var/lib/boss/identity/master.key'
    pure = PurePosixPath(key_path)
    prefix = PurePosixPath('/var/lib/boss/identity')
    if '..' in pure.parts or not pure.is_relative_to(prefix) or pure == prefix:
        fail('Master key is outside the identity volume; a reviewed external-key backup is required.')
    result['master_key_relative'] = str(pure.relative_to(prefix))
    result['api_image'] = services['api']['image']
    result['all_volumes'] = [v['name'] for v in config.get('volumes', {}).values()]
    return result


# ---- retention (storage hygiene layer 1, BOSSAPP-1146) -------------------------------------
#
# Every upgrade writes a ~1 GB backup under BOSS_BACKUP_DIR and nothing ever removed one: an
# operator's laptop held 358 of them (170 GB) after six weeks. The rule, applied after every
# successful backup and on demand (`backup_archive.py retention DIR`):
#
#   keep the newest BOSS_BACKUP_KEEP (5) and the newest of each day of the last
#   BOSS_BACKUP_KEEP_DAYS (7), within BOSS_BACKUP_CAP_GB (10) in total; the oldest go first; the
#   backup just taken (and, failing that, the newest one) is never removed. One a day, not every
#   one: an install upgraded every hour or two otherwise kept them all and sat at the cap.
#
# Only directories BOSS's backup.sh named (`boss-<UTC stamp>-<pid>`) are candidates; anything
# else in the directory (an operator's own copy, the legacy offline dumps) is never touched.
BACKUP_NAME = re.compile(r'^boss-(\d{8}T\d{6}Z)-\d+$')
RETENTION_DEFAULTS = {'keep': 5, 'keep_days': 7, 'cap_gb': 10.0}
#: The cap wins over "keep N" and "keep N days" — but never below this many of the newest
#: backups, so a rollback to the release before last stays possible (review of 02d79ce5e).
CAP_FLOOR = 3


def _tree_bytes(path):
    """Bytes under `path`, without following symlinks (a backup holds only regular files)."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _backup_time(path, match):
    """The backup's moment from its name; the directory's mtime when the name cannot be read."""
    import datetime as _dt
    try:
        return _dt.datetime.strptime(match[1], '%Y%m%dT%H%M%SZ').replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return _dt.datetime.fromtimestamp(path.stat().st_mtime, tz=_dt.timezone.utc)


def _manifest_install_id(path):
    try:
        data = json.loads((Path(path) / 'manifest.json').read_text())
    except (OSError, ValueError):
        return None
    return str(data.get('install_id') or '') if isinstance(data, dict) else None


def list_backups(root, install_id=None):
    """[{path, time, bytes}] for every backup directory under `root`, newest first. With
    `install_id`, only the backups whose manifest.json names that install (the steward's label
    gate): another install's backups sharing the directory, or a test's, are never candidates."""
    out = []
    root = Path(root)
    if not root.is_dir():
        return out
    for child in root.iterdir():
        match = BACKUP_NAME.match(child.name)
        if not match or child.is_symlink() or not child.is_dir():
            continue
        if install_id is not None and _manifest_install_id(child) != install_id:
            continue
        out.append({'path': child, 'time': _backup_time(child, match), 'bytes': _tree_bytes(child)})
    out.sort(key=lambda b: b['time'], reverse=True)
    return out


def retention_plan(backups, *, keep, keep_days, cap_bytes, protect=None, now=None):
    """Pure: which backups stay and which go, each with its reason. `backups` newest first.

    Returns (kept, removed): lists of {path, time, bytes, reason}."""
    import datetime as _dt
    now = now or _dt.datetime.now(tz=_dt.timezone.utc)
    keep = max(1, int(keep))
    protect = Path(protect).resolve() if protect else None
    horizon = now - _dt.timedelta(days=max(0, float(keep_days)))
    # A stamp from the future (a host whose clock was wrong) is not "the newest for ever":
    # it counts as taken now, and the one really just taken is still protected by --protect.
    backups = sorted(({**b, 'time': min(b['time'], now)} for b in backups),
                     key=lambda b: b['time'], reverse=True)
    kept, removed = [], []
    # ONE A DAY inside the window (beyond the newest N). Every upgrade takes a ~1 GB backup, and an
    # install upgraded every hour or two kept ALL of them for keep_days, so the set sat at the cap
    # (19 GB on the operator's laptop, 2026-12-03). A day already covered keeps no second one.
    days_kept = set()
    for index, backup in enumerate(backups):
        path = Path(backup['path'])
        day = backup['time'].astimezone(_dt.timezone.utc).date()
        if protect is not None and path.resolve() == protect:
            reason = 'the backup just taken'
        elif index == 0:
            reason = 'the newest backup'
        elif index < keep:
            reason = 'among the newest %d' % keep
        elif backup['time'] >= horizon and day not in days_kept:
            reason = 'the newest of its day, less than %g days old' % float(keep_days)
        elif backup['time'] >= horizon:
            removed.append({**backup, 'reason': 'a newer backup of the same day is kept'})
            continue
        else:
            removed.append({**backup, 'reason': 'older than the newest %d and more than %g days old'
                            % (keep, float(keep_days))})
            continue
        days_kept.add(day)
        kept.append({**backup, 'reason': reason})
    # THE CAP WINS over "keep N" and "keep N days": a cap the rules can exceed is not a cap.
    # Oldest first; never the protected one, and never below the CAP_FLOOR newest (a rollback
    # to the release before last must stay possible even on a small disk).
    if cap_bytes and cap_bytes > 0:
        total = sum(b['bytes'] for b in kept)
        floor = {id(b) for b in kept[:CAP_FLOOR]}
        for backup in reversed(kept[:]):
            if total <= cap_bytes:
                break
            if backup['reason'] == 'the backup just taken' or id(backup) in floor:
                continue
            kept.remove(backup)
            total -= backup['bytes']
            removed.append({**backup, 'reason': 'over the %.1f GB cap' % (cap_bytes / 1e9)})
    removed.sort(key=lambda b: b['time'])
    return kept, removed


def _gb(n):
    return '%.1f GB' % (n / 1e9)


def retention_main(argv):
    parser = argparse.ArgumentParser(
        prog='backup_archive.py retention',
        description='Remove old pre-upgrade backups: keep the newest N and one a day for the last D days, '
                    'within a size cap (which wins, but never below the newest %d). Logs one '
                    'line per removal to stderr; the backup named by --protect is never '
                    'removed.' % CAP_FLOOR)
    parser.add_argument('root', help='the backups directory (BOSS_BACKUP_DIR, ~/boss-backups)')
    parser.add_argument('--keep', type=int, default=RETENTION_DEFAULTS['keep'])
    parser.add_argument('--keep-days', type=float, default=RETENTION_DEFAULTS['keep_days'])
    parser.add_argument('--cap-gb', type=float, default=RETENTION_DEFAULTS['cap_gb'])
    parser.add_argument('--protect', default=None, help='the backup just taken')
    parser.add_argument('--dry-run', action='store_true', help='say what would go; remove nothing')
    parser.add_argument('--install-id', default=None,
                        help="only this install's backups (manifest.json install_id) are candidates")
    args = parser.parse_args(argv)
    if args.install_id is not None and not args.install_id.strip():
        parser.error('--install-id is empty: without the install id no backup can be told to be ours')
    if args.keep < 1:
        parser.error('--keep must be at least 1 (BOSS_BACKUP_KEEP)')
    if args.keep_days < 0 or args.cap_gb < 0:
        parser.error('--keep-days and --cap-gb cannot be negative')
    import datetime as _dt

    def log(line):
        print('backup retention: ' + line, file=sys.stderr)

    root = Path(args.root)
    if not root.is_dir():
        log('no backups directory at %s; nothing to do' % root)
        return 0
    backups = list_backups(root, install_id=args.install_id)
    kept, removed = retention_plan(backups, keep=args.keep, keep_days=args.keep_days,
                                   cap_bytes=args.cap_gb * 1e9, protect=args.protect)
    now = _dt.datetime.now(tz=_dt.timezone.utc)
    freed = 0
    verb = 'would remove' if args.dry_run else 'removed'
    for backup in removed:
        age_days = (now - backup['time']).total_seconds() / 86400
        if not args.dry_run:
            try:
                shutil.rmtree(backup['path'])
            except OSError as exc:
                log('could not remove %s: %s' % (backup['path'], exc.strerror or 'error'))
                continue
        freed += backup['bytes']
        log('%s %s (%s, %.0f days old): %s' % (verb, backup['path'], _gb(backup['bytes']),
                                                age_days, backup['reason']))
    for backup in kept:
        log('kept %s (%s): %s' % (backup['path'].name, _gb(backup['bytes']), backup['reason']))
    log('%s: kept %d (%s), %s %d (%s); rule: newest %d, one a day for %g days, %.1f GB cap' % (
        root, len(kept), _gb(sum(b['bytes'] for b in kept)), verb, len(removed), _gb(freed),
        args.keep, args.keep_days, args.cap_gb))
    return 0


def _split_recipients(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        for item in re.split(r'[,\n]+', raw):
            item = item.strip()
            if item:
                out.append(item)
    return out


def _resolve_create_encryption(args, root: Path) -> tuple[str, dict]:
    allow_unencrypted = bool(args.allow_unencrypted_local or os.environ.get('BOSS_BACKUP_ALLOW_UNENCRYPTED') == '1')
    if args.no_encrypt:
        if not allow_unencrypted:
            fail('Unencrypted backups are refused by default. Pass --allow-unencrypted-local or set BOSS_BACKUP_ALLOW_UNENCRYPTED=1 for legacy local-only compatibility.')
        return 'none', {}
    if allow_unencrypted and not (
        args.age_recipient or args.gpg_recipient or args.key_file or args.key_dir
        or os.environ.get('BOSS_BACKUP_AGE_RECIPIENT') or os.environ.get('BOSS_BACKUP_GPG_RECIPIENT')
        or os.environ.get('BOSS_BACKUP_KEY_FILE') or os.environ.get('BOSS_BACKUP_PASSPHRASE')
    ):
        return 'none', {}

    age_recipients = _split_recipients(args.age_recipient or ([os.environ['BOSS_BACKUP_AGE_RECIPIENT']] if os.environ.get('BOSS_BACKUP_AGE_RECIPIENT') else []))
    if age_recipients:
        return 'age', {'age_recipients': age_recipients}

    gpg_recipient = (args.gpg_recipient or os.environ.get('BOSS_BACKUP_GPG_RECIPIENT') or '').strip()
    if gpg_recipient:
        return 'gpg', {'gpg_recipient': gpg_recipient}

    key_file_arg = args.key_file or os.environ.get('BOSS_BACKUP_KEY_FILE')
    if key_file_arg:
        key_path = Path(key_file_arg)
        if _is_within(key_path, root):
            fail('Backup operator keyfile must be outside the backup archive directory.')
        return 'aead', {'key_bytes': load_key_bytes(key_path), 'key_file': key_path}

    passphrase = os.environ.get('BOSS_BACKUP_PASSPHRASE')
    if passphrase:
        return 'aead', {'passphrase': passphrase}

    key_dir_arg = args.key_dir or os.environ.get('BOSS_BACKUP_KEY_DIR')
    if key_dir_arg:
        key_path = ensure_key_file(Path(key_dir_arg), forbidden_root=root)
        return 'aead', {'key_bytes': load_key_bytes(key_path), 'key_file': key_path}

    fail('Backup encryption is required. Configure --age-recipient, --gpg-recipient, --key-file, --key-dir, or BOSS_BACKUP_PASSPHRASE (or --allow-unencrypted-local for legacy local-only compatibility).')


def create_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='backup_archive.py create', description='Create a verified (and encrypted by default) recovery archive.')
    parser.add_argument('path')
    parser.add_argument('metadata')
    parser.add_argument('excluded')
    parser.add_argument('--age-recipient', action='append', default=[])
    parser.add_argument('--gpg-recipient', default=None)
    parser.add_argument('--key-file', default=None)
    parser.add_argument('--key-dir', default=None)
    parser.add_argument('--master-key-out', default=None)
    parser.add_argument('--exclude-master-key', action='store_true')
    parser.add_argument('--master-key-age-recipient', action='append', default=[])
    parser.add_argument('--master-key-gpg-recipient', default=None)
    parser.add_argument('--master-key-wrap-key', default=None)
    parser.add_argument('--no-encrypt', action='store_true')
    parser.add_argument('--allow-unencrypted-local', action='store_true')
    args = parser.parse_args(argv)

    root = Path(args.path)
    metadata = json.loads(Path(args.metadata).read_text())
    secrets = [s.encode() for s in json.loads(Path(args.excluded).read_text()) if s]
    archive_members(root / 'artifacts.tar', secrets=secrets)
    source_commit = (root / 'source-commit').read_text().strip()
    manifest = {**metadata, 'source_commit': source_commit}
    if metadata.get('repos_volume'):
        if not (root / 'repos.tar').exists():
            fail('The install keeps local repositories, but they were not archived.')
        archive_members(root / 'repos.tar', secrets=secrets)
        manifest['repositories'] = repo_inventory(root / 'repos.tar')
    else:
        manifest.pop('repos_volume', None)
        (root / 'repos.tar').unlink(missing_ok=True)
    manifest['key_check_value'] = key_check(root, manifest, secrets=secrets)

    method, enc_opts = _resolve_create_encryption(args, root)
    names = sorted(REQUIRED | {name for name in OPTIONAL if (root / name).exists()})

    if method == 'none':
        print('WARNING: Creating an UNENCRYPTED local backup archive (--allow-unencrypted-local / BOSS_BACKUP_ALLOW_UNENCRYPTED=1). '
              'Plaintext .env and master.key will reside on disk; do NOT upload unencrypted backups off-host.', file=sys.stderr)
        manifest['format'] = FORMAT
        manifest['complete'] = True
        manifest['files'] = {name: digest(root / name) for name in names}
        validate(root, manifest)
        _write_private_bytes(root / 'manifest.json', (json.dumps(manifest, indent=2) + '\n').encode('utf-8'))
        return 0

    # Format 2: separate master.key from data and encrypt the data payload.
    env_secrets = _collect_env_secrets(root / '.env')
    master_key_rel = manifest['master_key_relative']
    master_key_bytes = split_identity_tar(root / 'identity.tar', master_key_rel)
    if master_key_bytes is not None:
        env_secrets.append(master_key_bytes.decode('utf-8', errors='ignore').strip())

    exclude_mk = bool(args.exclude_master_key or os.environ.get('BOSS_BACKUP_EXCLUDE_MASTER_KEY') == '1')
    escrow_info: dict = {
        'mode': 'absent',
        'included': False,
        'path': None,
        'relative_target': master_key_rel,
    }
    escrow_path_written: Path | None = None
    if master_key_bytes is not None:
        if exclude_mk:
            escrow_info = {
                'mode': 'external',
                'included': False,
                'path': None,
                'relative_target': master_key_rel,
            }
        else:
            mk_out_arg = args.master_key_out or os.environ.get('BOSS_BACKUP_MASTER_KEY_OUT')
            if mk_out_arg:
                escrow_path = Path(mk_out_arg)
            else:
                escrow_dir = Path(
                    args.key_dir
                    or os.environ.get('BOSS_BACKUP_KEY_DIR')
                    or (enc_opts['key_file'].parent if 'key_file' in enc_opts else Path.home() / '.boss-backup-keys')
                )
                escrow_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(escrow_dir, 0o700)
                escrow_path = escrow_dir / f'{root.name}.master.key.enc'
            if _is_within(escrow_path, root):
                fail('Master-key escrow file must be stored outside the backup archive directory.')
            escrow_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

            # Allow an independent wrapping key/recipient for master.key escrow.
            mk_age = _split_recipients(
                args.master_key_age_recipient
                or ([os.environ['BOSS_BACKUP_MASTER_KEY_AGE_RECIPIENT']] if os.environ.get('BOSS_BACKUP_MASTER_KEY_AGE_RECIPIENT') else [])
            )
            mk_gpg = (args.master_key_gpg_recipient or os.environ.get('BOSS_BACKUP_MASTER_KEY_GPG_RECIPIENT') or '').strip()
            mk_wrap = args.master_key_wrap_key or os.environ.get('BOSS_BACKUP_MASTER_KEY_WRAP_KEY_FILE')
            if mk_age:
                escrow_method, escrow_opts = 'age', {'age_recipients': mk_age}
            elif mk_gpg:
                escrow_method, escrow_opts = 'gpg', {'gpg_recipient': mk_gpg}
            elif mk_wrap:
                wrap_path = Path(mk_wrap)
                if _is_within(wrap_path, root):
                    fail('Master-key wrap key must be outside the backup archive directory.')
                escrow_method, escrow_opts = 'aead', {'key_bytes': load_key_bytes(wrap_path)}
            else:
                escrow_method, escrow_opts = method, enc_opts

            mk_plain = root / '.master.key.staging'
            try:
                _write_private_bytes(mk_plain, master_key_bytes)
                escrow_enc_meta = _encrypt_file(
                    mk_plain,
                    escrow_path,
                    method=escrow_method,
                    age_recipients=escrow_opts.get('age_recipients'),
                    gpg_recipient=escrow_opts.get('gpg_recipient'),
                    key_bytes=escrow_opts.get('key_bytes'),
                    passphrase=escrow_opts.get('passphrase'),
                    purpose='master-key-escrow',
                )
            finally:
                mk_plain.unlink(missing_ok=True)
            escrow_path_written = escrow_path
            escrow_info = {
                'mode': 'separate_wrapped',
                'included': False,
                'filename': escrow_path.name,
                'path': str(escrow_path),
                'sha256': digest(escrow_path),
                'encryption_method': escrow_enc_meta['method'],
                'algorithm': escrow_enc_meta['algorithm'],
                'relative_target': master_key_rel,
            }

    inner_files = {name: digest(root / name) for name in names}
    payload_tar = root / '.payload.tar.tmp'
    payload_enc = root / 'payload.tar.enc'
    try:
        _pack_payload_tar(root, names, payload_tar)
        enc_meta = _encrypt_file(
            payload_tar,
            payload_enc,
            method=method,
            age_recipients=enc_opts.get('age_recipients'),
            gpg_recipient=enc_opts.get('gpg_recipient'),
            key_bytes=enc_opts.get('key_bytes'),
            passphrase=enc_opts.get('passphrase'),
            purpose='backup-payload',
        )
    finally:
        payload_tar.unlink(missing_ok=True)

    # Remove all plaintext sensitive staging files from the backup directory.
    for name in names:
        if name != 'source-commit':
            (root / name).unlink(missing_ok=True)

    manifest.update({
        'format': ENCRYPTED_FORMAT,
        'complete': True,
        'encrypted': True,
        'encryption': enc_meta,
        'master_key_included': False,
        'master_key_escrow': escrow_info,
        'inner_files': inner_files,
        'files': {
            'payload.tar.enc': digest(payload_enc),
            'source-commit': digest(root / 'source-commit'),
        },
    })
    rendered = json.dumps(manifest, indent=2) + '\n'
    _assert_no_secrets_in_text(rendered, env_secrets, 'manifest.json')
    _assert_no_secrets_in_text((root / 'source-commit').read_text(), env_secrets, 'source-commit')
    validate(root, manifest)
    _write_private_bytes(root / 'manifest.json', rendered.encode('utf-8'))

    if 'key_file' in enc_opts:
        print(f'Encrypted backup archive created (method={enc_meta["method"]}, algorithm={enc_meta["algorithm"]}, '
              f'operator_key={enc_opts["key_file"]}).', file=sys.stderr)
    else:
        print(f'Encrypted backup archive created (method={enc_meta["method"]}, algorithm={enc_meta["algorithm"]}).',
              file=sys.stderr)
    if escrow_path_written is not None:
        print(f'Separate master.key escrow written outside archive: {escrow_path_written}', file=sys.stderr)
    return 0


def validate_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='backup_archive.py validate')
    parser.add_argument('path')
    parser.add_argument('--verify-decrypt', action='store_true')
    parser.add_argument('--key-file', default=None)
    parser.add_argument('--key-dir', default=None)
    parser.add_argument('--age-identity', default=None)
    parser.add_argument('--master-key-escrow', default=None)
    parser.add_argument('--master-key-file', default=None)
    parser.add_argument('--master-key-wrap-key', default=None)
    parser.add_argument('--master-key-age-identity', default=None)
    args = parser.parse_args(argv)
    root = Path(args.path)
    manifest = validate(root)
    if args.verify_decrypt and manifest.get('format') == ENCRYPTED_FORMAT:
        with tempfile.TemporaryDirectory(prefix='boss-backup-verify-') as tmp:
            extract_encrypted(
                root,
                Path(tmp),
                key_file=Path(args.key_file) if args.key_file else None,
                key_dir=Path(args.key_dir) if args.key_dir else None,
                age_identity=Path(args.age_identity) if args.age_identity else None,
                master_key_escrow=Path(args.master_key_escrow) if args.master_key_escrow else None,
                master_key_file=Path(args.master_key_file) if args.master_key_file else None,
                master_key_wrap_key=Path(args.master_key_wrap_key) if args.master_key_wrap_key else None,
                master_key_age_identity=Path(args.master_key_age_identity) if args.master_key_age_identity else None,
            )
    return 0


def extract_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='backup_archive.py extract')
    parser.add_argument('path')
    parser.add_argument('dest')
    parser.add_argument('--key-file', default=None)
    parser.add_argument('--key-dir', default=None)
    parser.add_argument('--age-identity', default=None)
    parser.add_argument('--master-key-escrow', default=None)
    parser.add_argument('--master-key-file', default=None)
    parser.add_argument('--master-key-wrap-key', default=None)
    parser.add_argument('--master-key-age-identity', default=None)
    parser.add_argument('--no-master-key', action='store_true')
    args = parser.parse_args(argv)
    extract_encrypted(
        Path(args.path),
        Path(args.dest),
        key_file=Path(args.key_file) if args.key_file else None,
        key_dir=Path(args.key_dir) if args.key_dir else None,
        age_identity=Path(args.age_identity) if args.age_identity else None,
        master_key_escrow=Path(args.master_key_escrow) if args.master_key_escrow else None,
        master_key_file=Path(args.master_key_file) if args.master_key_file else None,
        master_key_wrap_key=Path(args.master_key_wrap_key) if args.master_key_wrap_key else None,
        master_key_age_identity=Path(args.master_key_age_identity) if args.master_key_age_identity else None,
        include_master_key=not args.no_master_key,
    )
    return 0


def upload_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='backup_archive.py upload')
    parser.add_argument('path')
    parser.add_argument('s3_uri')
    parser.add_argument('--kms-key-id', default=None)
    parser.add_argument('--endpoint-url', default=None)
    args = parser.parse_args(argv)
    kms = args.kms_key_id or os.environ.get('BOSS_BACKUP_S3_KMS_KEY_ID')
    endpoint = args.endpoint_url or os.environ.get('BOSS_BACKUP_S3_ENDPOINT_URL') or os.environ.get('S3_ENDPOINT')
    uploaded = upload_backup_s3(Path(args.path), args.s3_uri, kms_key_id=kms, endpoint_url=endpoint)
    for uri in uploaded:
        print(f'Uploaded encrypted backup artifact (SSE enabled): {uri}', file=sys.stderr)
    return 0


def _hydrated_env_lines(source: Path, scratch: Path) -> list[str]:
    """The .env lines with each generated secret's value in place of its NAME_FILE reference
    (scripts/install/env_secrets.py, THREAT_MODEL R11). The backup carries the keys inside the
    encrypted archive as before, and a restored .env works with or without its secrets/ folder.
    The next install or update moves them out of .env again."""
    import importlib.util
    import tempfile

    helper = Path(__file__).with_name('env_secrets.py')
    if not helper.is_file():
        return source.read_text().splitlines()
    spec = importlib.util.spec_from_file_location('env_secrets', helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fd, tmp = tempfile.mkstemp(prefix='.env.hydrated.', dir=scratch)
    os.close(fd)
    try:
        module.hydrate(source, Path(tmp))
        return Path(tmp).read_text().splitlines()
    finally:
        os.unlink(tmp)


def main():
    if len(sys.argv) > 1:
        sub = sys.argv[1]
        if sub == 'retention':
            sys.exit(retention_main(sys.argv[2:]))
        if sub == 'create':
            sys.exit(create_main(sys.argv[2:]))
        if sub == 'validate':
            sys.exit(validate_main(sys.argv[2:]))
        if sub == 'extract':
            sys.exit(extract_main(sys.argv[2:]))
        if sub == 'upload':
            sys.exit(upload_main(sys.argv[2:]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['validate', 'create', 'layout', 'env', 'scan', 'extract', 'upload', 'retention'])
    parser.add_argument('path', nargs='?')
    parser.add_argument('extra', nargs='*')
    args = parser.parse_args()
    if args.command == 'layout':
        print(json.dumps(layout(json.load(sys.stdin))))
    elif args.command == 'env':
        source, target, excluded = Path(args.path), Path(args.extra[0]), Path(args.extra[1])
        lines, secrets = [], []
        for line in _hydrated_env_lines(source, target.parent):
            match = re.match(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$', line)
            if match and match[1] in BLOCKED:
                value = dotenv_session_value(match[2])
                if value:
                    secrets.extend(session_values(value))
                line = match[1] + '='
            elif re.match(r'^\s*(?:export\s+)?(?:CLAUDE_CODE_OAUTH_TOKEN|CODEX_AUTH_JSON)\b', line):
                fail('Unsupported CLI session assignment requires a reviewed backup.')
            lines.append(line)
        target.write_text('\n'.join(lines) + '\n')
        target.chmod(0o600)
        excluded.write_text(json.dumps(secrets))
        excluded.chmod(0o600)
    elif args.command == 'scan':
        secrets = [s.encode() for s in json.loads(Path(args.path).read_text()) if s]
        scan(sys.stdin.buffer, secrets)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, tarfile.TarError) as exc:
        # Do not echo parser values, SQL, key bytes, or environment content.
        message = str(exc) if type(exc) is ValueError else 'Archive input is missing or invalid.'
        print('Recovery archive refused: ' + message, file=sys.stderr)
        sys.exit(1)
