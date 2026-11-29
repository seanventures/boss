"""BOSSAPP-1530 (R20): Encrypted backups, separated master.key escrow, S3 SSE, and restore drill."""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
INSTALL = REPO / "scripts" / "install"

_SPEC = importlib.util.spec_from_file_location("backup_archive", INSTALL / "backup_archive.py")
backup_archive = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backup_archive)


def _write_tar(path: Path, members: list[tuple[str, bytes, int]]) -> None:
    with tarfile.open(path, "w") as out:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.mode = mode
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    path.chmod(0o600)


def _all_archive_bytes(root: Path) -> bytes:
    chunks: list[bytes] = []
    for entry in sorted(root.rglob("*")):
        if entry.is_file():
            chunks.append(entry.read_bytes())
    return b"\n".join(chunks)


def _setup_backup_fixture(tmp_path: Path):
    """Build a realistic BOSS install checkout + inert Docker shim for scripted backup/restore drills."""
    install = tmp_path / "install"
    (install / "scripts" / "install").mkdir(parents=True)
    for rel in (
        "scripts/install/community-compose.yml",
        "scripts/install/recovery_guard.py",
        "scripts/sandbox/entrypoint.sh",
        "Dockerfile.community",
    ):
        dst = install / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, dst)

    source_commit = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    (install / ".boss-shipped-commit").write_text(source_commit + "\n")

    secrets = {
        "BOSS_DB_PASSWORD": "db-pass-super-secret-1530-xyz",
        "BOSS_KMS_MASTER_KEY": "kms-master-secret-key-1530-abc",
        "BOSS_API_KEY": "boss-api-owner-secret-1530-def",
        "INFISICAL_ENCRYPTION_KEY": "infisical-enc-key-1530-ghi",
        "OPENAI_API_KEY": "sk-proj-synthetic-secret-1530-jkl",
    }
    env_text = "\n".join(f"{k}={v}" for k, v in secrets.items()) + "\nBOSS_INSTALL_ID=inst_0123456789abcdef\n"
    (install / ".env").write_text(env_text)
    (install / ".env").chmod(0o600)

    master_key_raw = os.urandom(32)
    master_key_b64 = base64.b64encode(master_key_raw)
    kcv = hmac.new(master_key_raw, b"BOSS-VAULT-KCV-v1", hashlib.sha256).digest()[:16].hex()

    identity_tar = tmp_path / "fixture-identity.tar"
    _write_tar(
        identity_tar,
        [
            ("master.key", master_key_b64, 0o600),
            ("vault-meta.txt", b"non-key-identity-metadata\n", 0o600),
        ],
    )
    artifacts_tar = tmp_path / "fixture-artifacts.tar"
    _write_tar(
        artifacts_tar,
        [("build-artifact.txt", b"artifact-payload-1530-exact-bytes\n", 0o600)],
    )
    dump_bytes = b"PGDMP-SYNTHETIC-BOSS-DUMP-SECRET-ROW-1530-PLAINTEXT-CHECK\n"
    dump_file = tmp_path / "fixture-boss.dump"
    dump_file.write_bytes(dump_bytes)

    layout = {
        "services": {
            "api": {
                "image": "boss-community-api:boss-community",
                "volumes": [
                    {"type": "volume", "target": "/var/lib/boss/identity", "source": "boss_community_identity"},
                    {"type": "volume", "target": "/var/lib/boss/artifacts", "source": "boss_community_artifacts"},
                ],
            },
            "db": {
                "volumes": [
                    {"type": "volume", "target": "/var/lib/postgresql/data", "source": "boss_community_pg"},
                ],
            },
        },
        "volumes": {
            "boss_community_identity": {"name": "boss-community_boss_community_identity"},
            "boss_community_artifacts": {"name": "boss-community_boss_community_artifacts"},
            "boss_community_pg": {"name": "boss-community_boss_community_pg"},
        },
    }

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws_log = tmp_path / "aws-calls.jsonl"
    fake_aws = bin_dir / "aws"
    fake_aws.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "with open(os.environ['BOSS_TEST_AWS_LOG'], 'a') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(0)\n"
    )
    fake_aws.chmod(0o755)

    restore_capture = tmp_path / "restore-capture"
    restore_capture.mkdir()

    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "cap = Path(os.environ['BOSS_TEST_CAPTURE'])\n"
        "if args[:1] == ['info']:\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['image', 'inspect']:\n"
        "    if '--format' in args and '{{.Id}}' in args[args.index('--format') + 1]:\n"
        "        print('sha256:' + '2' * 64)\n"
        "    sys.exit(0)\n"
        "if args[:1] == ['inspect']:\n"
        "    print('sha256:' + '1' * 64)\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['volume', 'inspect']:\n"
        "    if '--format' in args:\n"
        "        vols = json.loads((cap / 'created-volumes.json').read_text())\n"
        "        v = vols[args[-1]]\n"
        "        print(f\"{v['project']}|{v['logical']}\")\n"
        "        sys.exit(0)\n"
        "    # During backup, source volumes exist; during restore, new target volumes do not exist yet.\n"
        "    if args[-1].startswith('boss-community_'):\n"
        "        sys.exit(0)\n"
        "    sys.exit(1)\n"
        "if args[:2] == ['volume', 'create']:\n"
        "    p = cap / 'created-volumes.json'\n"
        "    vols = json.loads(p.read_text()) if p.exists() else {}\n"
        "    labels = [args[i + 1] for i, a in enumerate(args) if a == '--label']\n"
        "    vols[args[-1]] = {'project': labels[0].split('=', 1)[1], 'logical': labels[1].split('=', 1)[1]}\n"
        "    p.write_text(json.dumps(vols))\n"
        "    sys.exit(0)\n"
        "if args[:1] == ['ps']:\n"
        "    sys.exit(0)\n"
        "if args[:1] == ['run']:\n"
        "    joined = ' '.join(args)\n"
        "    if '--entrypoint pg_restore' in joined:\n"
        "        (cap / 'validated-dump.bin').write_bytes(sys.stdin.buffer.read())\n"
        "        sys.exit(0)\n"
        "    if '--mount type=volume,src=' in joined and 'dst=/recovery' in joined:\n"
        "        (cap / 'hold.json').write_bytes(sys.stdin.buffer.read())\n"
        "        sys.exit(0)\n"
        "    if '--mount type=volume,src=' in joined and 'dst=/restore' in joined:\n"
        "        mount = [a for a in args if a.startswith('type=volume,src=')][0]\n"
        "        vol_name = mount.split('src=', 1)[1].split(',', 1)[0]\n"
        "        (cap / f'restored-{vol_name}.tar').write_bytes(sys.stdin.buffer.read())\n"
        "        sys.exit(0)\n"
        "    sys.exit(0)\n"
        "if args[:1] == ['compose']:\n"
        "    joined = ' '.join(args)\n"
        "    if 'config --format json' in joined:\n"
        "        # If restore passes -p <project>, synthesize layout for that project.\n"
        "        if '-p' in args:\n"
        "            proj = args[args.index('-p') + 1]\n"
        "            compose_f = args[args.index('-f') + 1] if '-f' in args else ''\n"
        "            if compose_f.endswith('offline-compose.json'):\n"
        "                cfg = {\n"
        "                    'services': {\n"
        "                        'db': {'image': 'sha256:' + '1' * 64, 'volumes': [{'type': 'volume', 'target': '/var/lib/postgresql/data', 'source': 'boss_community_pg'}]},\n"
        "                    },\n"
        "                    'volumes': {\n"
        "                        'boss_community_pg': {'name': f'{proj}_boss_community_pg'},\n"
        "                    },\n"
        "                }\n"
        "            else:\n"
        "                cfg = {\n"
        "                    'services': {\n"
        "                        'db': {'image': 'sha256:' + '1' * 64, 'volumes': [{'type': 'volume', 'target': '/var/lib/postgresql/data', 'source': 'boss_community_pg'}]},\n"
        "                        'api': {'image': 'sha256:' + '2' * 64, 'volumes': [\n"
        "                            {'type': 'volume', 'target': '/var/lib/boss/identity', 'source': 'boss_community_identity'},\n"
        "                            {'type': 'volume', 'target': '/var/lib/boss/artifacts', 'source': 'boss_community_artifacts'},\n"
        "                        ]},\n"
        "                    },\n"
        "                    'volumes': {\n"
        "                        'boss_community_pg': {'name': f'{proj}_boss_community_pg'},\n"
        "                        'boss_community_identity': {'name': f'{proj}_boss_community_identity'},\n"
        "                        'boss_community_artifacts': {'name': f'{proj}_boss_community_artifacts'},\n"
        "                    },\n"
        "                }\n"
        "            print(json.dumps(cfg))\n"
        "            sys.exit(0)\n"
        "        print(os.environ['BOSS_TEST_LAYOUT'])\n"
        "        sys.exit(0)\n"
        "    if 'ps --status running --services' in joined:\n"
        "        print('db')\n"
        "        sys.exit(0)\n"
        "    if 'ps --all --services' in joined:\n"
        "        print('db')\n"
        "        sys.exit(0)\n"
        "    if 'ps --all -q api' in joined:\n"
        "        sys.exit(0)\n"
        "    if 'ps --all -q db' in joined:\n"
        "        print('fixture-db-container')\n"
        "        sys.exit(0)\n"
        "    if 'pg_isready' in joined:\n"
        "        sys.exit(0)\n"
        "    if 'pg_dump' in joined:\n"
        "        sys.stdout.buffer.write(Path(os.environ['BOSS_TEST_DUMP']).read_bytes())\n"
        "        sys.exit(0)\n"
        "    if 'pg_restore --file=-' in joined:\n"
        "        sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
        "        sys.exit(0)\n"
        "    if 'pg_restore -U boss -d boss' in joined:\n"
        "        (cap / 'restored-boss.dump').write_bytes(sys.stdin.buffer.read())\n"
        "        sys.exit(0)\n"
        "    if 'to_regclass' in joined:\n"
        "        print('t')\n"
        "        sys.exit(0)\n"
        "    if 'identity_vault_keks' in joined:\n"
        "        print(os.environ['BOSS_TEST_IDENTITY_STATE'])\n"
        "        sys.exit(0)\n"
        "    if 'pg_database' in joined:\n"
        "        sys.exit(0)\n"
        "    if '--entrypoint tar api' in joined:\n"
        "        if '/var/lib/boss/identity' in joined:\n"
        "            sys.stdout.buffer.write(Path(os.environ['BOSS_TEST_IDENTITY_TAR']).read_bytes())\n"
        "        else:\n"
        "            sys.stdout.buffer.write(Path(os.environ['BOSS_TEST_ARTIFACTS_TAR']).read_bytes())\n"
        "        sys.exit(0)\n"
        "    if 'up -d' in joined:\n"
        "        sys.exit(0)\n"
        "sys.exit(0)\n"
    )
    fake_docker.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("BOSS_BACKUP_")},
        "HOME": str(home),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "BOSS_PYTHON": sys.executable,
        "BOSS_TEST_LAYOUT": json.dumps(layout),
        "BOSS_TEST_DUMP": str(dump_file),
        "BOSS_TEST_IDENTITY_TAR": str(identity_tar),
        "BOSS_TEST_ARTIFACTS_TAR": str(artifacts_tar),
        "BOSS_TEST_IDENTITY_STATE": json.dumps({"kcvs": [kcv], "items": 2}),
        "BOSS_TEST_AWS_LOG": str(aws_log),
        "BOSS_TEST_CAPTURE": str(restore_capture),
    }
    return {
        "install": install,
        "env": env,
        "secrets": secrets,
        "master_key_raw": master_key_raw,
        "master_key_b64": master_key_b64,
        "kcv": kcv,
        "dump_bytes": dump_bytes,
        "source_commit": source_commit,
        "aws_log": aws_log,
        "capture": restore_capture,
        "bin_dir": bin_dir,
    }


def _run_cmd(*args, env: dict[str, str], check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(a) for a in args],
        env=env,
        capture_output=True,
        text=True,
        check=check,
        timeout=60,
    )


def test_encrypted_backup_contains_zero_plaintext_secrets_and_separates_master_key(tmp_path: Path):
    fx = _setup_backup_fixture(tmp_path)
    backup_root = tmp_path / "backups"
    key_dir = tmp_path / "separate-keys"

    res = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", backup_root,
        "--key-dir", key_dir,
        "--no-retention",
        env=fx["env"],
    )
    assert res.returncode == 0, res.stderr
    backup_dir = Path(res.stdout.strip())
    assert backup_dir.is_dir()

    # Only encrypted payload + non-secret manifest + source-commit exist in the backup directory.
    names = sorted(p.name for p in backup_dir.iterdir())
    assert names == ["manifest.json", "payload.tar.enc", "source-commit"]

    # Byte-level proof: ZERO plaintext secrets from .env, master.key, or DB dump appear anywhere in the backup.
    archive_bytes = _all_archive_bytes(backup_dir)
    for secret_name, secret_val in fx["secrets"].items():
        assert secret_val.encode() not in archive_bytes, f"plaintext {secret_name} leaked into backup archive!"
    assert fx["master_key_b64"] not in archive_bytes
    assert fx["master_key_raw"] not in archive_bytes
    assert b"PGDMP-SYNTHETIC-BOSS-DUMP-SECRET-ROW-1530" not in archive_bytes
    assert b"artifact-payload-1530-exact-bytes" not in archive_bytes

    # Never leak secrets to stdout or stderr either.
    combined_io = res.stdout + res.stderr
    for secret_val in fx["secrets"].values():
        assert secret_val not in combined_io
    assert fx["master_key_b64"].decode() not in combined_io

    # Manifest confirms encryption and strict separation of master.key.
    manifest = json.loads((backup_dir / "manifest.json").read_text())
    assert manifest["format"] == 2
    assert manifest["complete"] is True
    assert manifest["encrypted"] is True
    assert manifest["encryption"]["method"] == "aead"
    assert manifest["encryption"]["algorithm"] == "aes-256-gcm"
    assert manifest["master_key_included"] is False
    escrow = manifest["master_key_escrow"]
    assert escrow["mode"] == "separate_wrapped"
    assert escrow["included"] is False
    escrow_path = Path(escrow["path"])
    assert escrow_path.is_file()
    assert escrow_path.parent.resolve() == key_dir.resolve()
    assert backup_dir.resolve() not in escrow_path.resolve().parents
    # Escrow file itself is encrypted (never plaintext master.key!).
    escrow_bytes = escrow_path.read_bytes()
    assert fx["master_key_b64"] not in escrow_bytes
    assert fx["master_key_raw"] not in escrow_bytes

    # Operator key was created outside the backup archive with 0600 permissions.
    op_key = key_dir / "operator.key"
    assert op_key.is_file() and (op_key.stat().st_mode & 0o077) == 0

    # Even if payload.tar.enc is decrypted alone, master.key is NOT inside identity.tar!
    decrypted_only = tmp_path / "payload-only"
    backup_archive.extract_encrypted(backup_dir, decrypted_only, key_file=op_key, include_master_key=False)
    with tarfile.open(decrypted_only / "identity.tar", "r:") as id_tar:
        id_members = [m.name.lstrip("./") for m in id_tar.getmembers()]
    assert "master.key" not in id_members
    assert "vault-meta.txt" in id_members


def test_restore_drill_round_trip_from_encrypted_archive_and_separate_escrow(tmp_path: Path):
    fx = _setup_backup_fixture(tmp_path)
    backup_root = tmp_path / "backups"
    key_file = tmp_path / "ops-keys" / "backup-operator.key"
    key_file.parent.mkdir(mode=0o700)
    key_file.write_bytes(base64.b64encode(os.urandom(32)) + b"\n")
    key_file.chmod(0o600)
    mk_wrap_key = tmp_path / "ops-keys" / "master-key-wrap.key"
    mk_wrap_key.write_bytes(base64.b64encode(os.urandom(32)) + b"\n")
    mk_wrap_key.chmod(0o600)
    escrow_out = tmp_path / "escrow-vault" / "boss-master.key.enc"

    bkp = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", backup_root,
        "--key-file", key_file,
        "--master-key-out", escrow_out,
        "--master-key-wrap-key", mk_wrap_key,
        "--no-retention",
        env=fx["env"],
    )
    assert bkp.returncode == 0, bkp.stderr
    backup_dir = Path(bkp.stdout.strip())
    assert escrow_out.is_file()

    # Prepare fresh target checkout for restore drill.
    fresh = tmp_path / "fresh-target"
    shutil.copytree(fx["install"], fresh, ignore=shutil.ignore_patterns(".env"))

    # Wrong operator key MUST fail closed before touching target .env or Docker.
    wrong_key = tmp_path / "ops-keys" / "wrong.key"
    wrong_key.write_bytes(base64.b64encode(os.urandom(32)) + b"\n")
    wrong_key.chmod(0o600)
    bad = _run_cmd(
        "bash", INSTALL / "restore.sh",
        "--backup", backup_dir,
        "--dir", fresh,
        "--project", "drill-bad",
        "--offline-data-only",
        "--key-file", wrong_key,
        "--master-key-escrow", escrow_out,
        "--master-key-wrap-key", mk_wrap_key,
        env=fx["env"],
    )
    assert bad.returncode != 0
    assert not (fresh / ".env").exists()

    # Wrong master.key wrap key MUST also fail closed.
    bad_wrap = _run_cmd(
        "bash", INSTALL / "restore.sh",
        "--backup", backup_dir,
        "--dir", fresh,
        "--project", "drill-bad-wrap",
        "--offline-data-only",
        "--key-file", key_file,
        "--master-key-escrow", escrow_out,
        "--master-key-wrap-key", wrong_key,
        env=fx["env"],
    )
    assert bad_wrap.returncode != 0
    assert not (fresh / ".env").exists()

    # Correct operator key + separate master.key escrow + wrap key succeeds end-to-end!
    restored = _run_cmd(
        "bash", INSTALL / "restore.sh",
        "--backup", backup_dir,
        "--dir", fresh,
        "--project", "drill-ok",
        "--offline-data-only",
        "--key-file", key_file,
        "--master-key-escrow", escrow_out,
        "--master-key-wrap-key", mk_wrap_key,
        env=fx["env"],
    )
    assert restored.returncode == 0, restored.stderr
    assert "Recovery data restored into project drill-ok. Application startup remains HELD." in restored.stdout

    # Verify exact DB dump recovered and passed to pg_restore.
    assert (fx["capture"] / "restored-boss.dump").read_bytes() == fx["dump_bytes"]
    assert (fx["capture"] / "validated-dump.bin").read_bytes() == fx["dump_bytes"]

    # Verify exact .env secrets recovered cleanly in the target checkout.
    restored_env = (fresh / ".env").read_text()
    for key_name, secret_val in fx["secrets"].items():
        assert f"{key_name}={secret_val}" in restored_env

    # Verify master.key was reconstituted cleanly into the restored identity volume!
    restored_id_tar = fx["capture"] / "restored-drill-ok_boss_community_identity.tar"
    assert restored_id_tar.is_file()
    with tarfile.open(restored_id_tar, "r:") as tar:
        mk_member = tar.extractfile("master.key")
        assert mk_member is not None
        assert mk_member.read() == fx["master_key_b64"]
        meta_member = tar.extractfile("vault-meta.txt")
        assert meta_member is not None
        assert meta_member.read() == b"non-key-identity-metadata\n"

    # Verify artifacts volume recovered cleanly.
    restored_art_tar = fx["capture"] / "restored-drill-ok_boss_community_artifacts.tar"
    with tarfile.open(restored_art_tar, "r:") as tar:
        art = tar.extractfile("build-artifact.txt")
        assert art is not None and art.read() == b"artifact-payload-1530-exact-bytes\n"


def test_unencrypted_backup_refused_by_default_and_opt_out_warns(tmp_path: Path):
    fx = _setup_backup_fixture(tmp_path)
    backup_root = tmp_path / "backups"

    # --no-encrypt without --allow-unencrypted-local is refused immediately.
    refused = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", backup_root,
        "--no-encrypt",
        "--no-retention",
        env=fx["env"],
    )
    assert refused.returncode == 2
    assert "refused by default" in refused.stderr.lower()
    assert not list(backup_root.glob("boss-*"))

    # backup_archive.py create without encryption flags also refuses.
    stage = tmp_path / "direct-stage"
    stage.mkdir(mode=0o700)
    (stage / ".env").write_text("BOSS_DB_PASSWORD=fixture\n")
    (stage / ".env").chmod(0o600)
    (stage / "source-commit").write_text(fx["source_commit"] + "\n")
    (stage / "source-commit").chmod(0o600)
    (stage / "boss.dump").write_bytes(fx["dump_bytes"])
    (stage / "boss.dump").chmod(0o600)
    _write_tar(stage / "artifacts.tar", [("a.txt", b"a", 0o600)])
    _write_tar(stage / "identity.tar", [("master.key", fx["master_key_b64"], 0o600)])
    meta = tmp_path / "meta.json"
    meta.write_text(json.dumps({
        "master_key_relative": "master.key",
        "identity_state": {"kcvs": [fx["kcv"]], "items": 1},
        "db_image_id": "sha256:" + "1" * 64,
        "api_image_id": "sha256:" + "2" * 64,
    }))
    excl = tmp_path / "excl.json"
    excl.write_text("[]")
    direct_refused = _run_cmd(
        sys.executable, INSTALL / "backup_archive.py", "create", stage, meta, excl,
        env={k: v for k, v in fx["env"].items() if not k.startswith("BOSS_BACKUP_")},
    )
    assert direct_refused.returncode != 0
    assert "encryption is required" in direct_refused.stderr.lower()

    # Explicit legacy opt-out works with loud warning, and refuses S3 upload.
    refused_s3 = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", backup_root,
        "--allow-unencrypted-local",
        "--s3-uri", "s3://boss-backups-bucket/prod",
        "--no-retention",
        env=fx["env"],
    )
    assert refused_s3.returncode == 2
    assert "unencrypted" in refused_s3.stderr.lower()

    allowed = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", backup_root,
        "--allow-unencrypted-local",
        "--no-retention",
        env=fx["env"],
    )
    assert allowed.returncode == 0, allowed.stderr
    assert "WARNING: Creating an UNENCRYPTED" in allowed.stderr
    legacy_dir = Path(allowed.stdout.strip())
    assert json.loads((legacy_dir / "manifest.json").read_text())["format"] == 1


def test_passphrase_and_exclude_master_key_and_tamper_detection(tmp_path: Path):
    fx = _setup_backup_fixture(tmp_path)
    backup_root = tmp_path / "backups"
    pass_env = {**fx["env"], "BOSS_BACKUP_PASSPHRASE": "correct-horse-battery-staple-1530"}

    bkp = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", backup_root,
        "--exclude-master-key",
        "--no-retention",
        env=pass_env,
    )
    assert bkp.returncode == 0, bkp.stderr
    backup_dir = Path(bkp.stdout.strip())
    manifest = json.loads((backup_dir / "manifest.json").read_text())
    assert manifest["encryption"]["kdf"] == "pbkdf2-hmac-sha256"
    assert manifest["master_key_escrow"]["mode"] == "external"

    # External master.key file supplied out-of-band during extract succeeds.
    ext_mk = tmp_path / "external-master.key"
    ext_mk.write_bytes(fx["master_key_b64"])
    ext_mk.chmod(0o600)
    staged = tmp_path / "pass-extract"
    backup_archive.extract_encrypted(
        backup_dir, staged, passphrase="correct-horse-battery-staple-1530", master_key_file=ext_mk
    )
    assert (staged / "boss.dump").read_bytes() == fx["dump_bytes"]

    # Missing external master.key fails closed for populated vault.
    with pytest.raises(ValueError, match="master.key"):
        backup_archive.extract_encrypted(
            backup_dir, tmp_path / "missing-mk", passphrase="correct-horse-battery-staple-1530"
        )

    # Wrong passphrase fails closed.
    with pytest.raises(ValueError, match="wrong operator key or passphrase"):
        backup_archive.extract_encrypted(
            backup_dir, tmp_path / "wrong-pass", passphrase="wrong-passphrase", master_key_file=ext_mk
        )

    # Tampering a single byte in payload.tar.enc fails authentication even if manifest hash were rewritten.
    tampered_dir = tmp_path / "tampered-backup"
    shutil.copytree(backup_dir, tampered_dir)
    tampered_dir.chmod(0o700)
    raw = bytearray((tampered_dir / "payload.tar.enc").read_bytes())
    raw[-1] ^= 0xFF
    (tampered_dir / "payload.tar.enc").write_bytes(bytes(raw))
    (tampered_dir / "payload.tar.enc").chmod(0o600)
    t_manifest = json.loads((tampered_dir / "manifest.json").read_text())
    t_manifest["files"]["payload.tar.enc"] = backup_archive.digest(tampered_dir / "payload.tar.enc")
    (tampered_dir / "manifest.json").write_text(json.dumps(t_manifest))
    with pytest.raises(ValueError):
        backup_archive.extract_encrypted(
            tampered_dir, tmp_path / "tampered-out",
            passphrase="correct-horse-battery-staple-1530", master_key_file=ext_mk
        )


def test_age_and_gpg_operator_key_modes_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify age and gpg CLI invocation paths end-to-end with deterministic local shims."""
    fx = _setup_backup_fixture(tmp_path)
    monkeypatch.setenv("PATH", fx["env"]["PATH"])
    # Deterministic reversible XOR+header shims for age and gpg so CI passes regardless of host binaries.
    age_shim = fx["bin_dir"] / "age"
    age_shim.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out = Path(args[args.index('-o') + 1])\n"
        "src = Path(args[-1])\n"
        "data = src.read_bytes()\n"
        "if '-d' in args:\n"
        "    assert data.startswith(b'AGE-SHIM:'), 'not age ciphertext'\n"
        "    out.write_bytes(bytes(b ^ 0x5A for b in data[9:]))\n"
        "else:\n"
        "    assert '-r' in args\n"
        "    out.write_bytes(b'AGE-SHIM:' + bytes(b ^ 0x5A for b in data))\n"
    )
    age_shim.chmod(0o755)

    gpg_shim = fx["bin_dir"] / "gpg"
    gpg_shim.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out = Path(args[args.index('--output') + 1])\n"
        "src = Path(args[-1])\n"
        "data = src.read_bytes()\n"
        "if '--decrypt' in args:\n"
        "    assert data.startswith(b'GPG-SHIM:'), 'not gpg ciphertext'\n"
        "    out.write_bytes(bytes(b ^ 0xA5 for b in data[9:]))\n"
        "else:\n"
        "    assert '--encrypt' in args and '--recipient' in args\n"
        "    out.write_bytes(b'GPG-SHIM:' + bytes(b ^ 0xA5 for b in data))\n"
    )
    gpg_shim.chmod(0o755)

    # 1. age round-trip
    age_key_dir = tmp_path / "age-keys"
    age_id = age_key_dir / "operator.agekey"
    age_key_dir.mkdir(mode=0o700)
    age_id.write_text("AGE-SECRET-KEY-1FIXTURE\n")
    age_id.chmod(0o600)
    age_res = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", tmp_path / "age-backups",
        "--key-dir", age_key_dir,
        "--age-recipient", "age1fixtureoperatorpublickey000000000000000000000000000000",
        "--no-retention",
        env=fx["env"],
    )
    assert age_res.returncode == 0, age_res.stderr
    age_bkp = Path(age_res.stdout.strip())
    assert json.loads((age_bkp / "manifest.json").read_text())["encryption"]["method"] == "age"
    assert fx["secrets"]["BOSS_KMS_MASTER_KEY"].encode() not in _all_archive_bytes(age_bkp)
    age_out = tmp_path / "age-extracted"
    backup_archive.extract_encrypted(age_bkp, age_out, age_identity=age_id, key_dir=age_key_dir)
    assert (age_out / "boss.dump").read_bytes() == fx["dump_bytes"]

    # 2. gpg round-trip
    gpg_key_dir = tmp_path / "gpg-keys"
    gpg_res = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", tmp_path / "gpg-backups",
        "--key-dir", gpg_key_dir,
        "--gpg-recipient", "ops-backup@example.invalid",
        "--no-retention",
        env=fx["env"],
    )
    assert gpg_res.returncode == 0, gpg_res.stderr
    gpg_bkp = Path(gpg_res.stdout.strip())
    assert json.loads((gpg_bkp / "manifest.json").read_text())["encryption"]["method"] == "gpg"
    assert fx["secrets"]["BOSS_KMS_MASTER_KEY"].encode() not in _all_archive_bytes(gpg_bkp)
    gpg_out = tmp_path / "gpg-extracted"
    backup_archive.extract_encrypted(gpg_bkp, gpg_out, key_dir=gpg_key_dir)
    assert (gpg_out / "boss.dump").read_bytes() == fx["dump_bytes"]


def test_s3_upload_sets_aes256_by_default_and_kms_when_configured_and_never_uploads_keys(tmp_path: Path):
    fx = _setup_backup_fixture(tmp_path)
    backup_root = tmp_path / "backups"
    key_dir = tmp_path / "keys-never-uploaded"

    # Default SSE: --sse AES256
    res_aes = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", backup_root,
        "--key-dir", key_dir,
        "--s3-uri", "s3://boss-enterprise-backups/prod",
        "--no-retention",
        env=fx["env"],
    )
    assert res_aes.returncode == 0, res_aes.stderr
    calls = [json.loads(line) for line in fx["aws_log"].read_text().splitlines()]
    assert len(calls) == 3
    uploaded_files = [Path(c[2]).name for c in calls]
    assert uploaded_files == ["payload.tar.enc", "manifest.json", "source-commit"]
    for call in calls:
        assert call[:2] == ["s3", "cp"]
        assert "--sse" in call
        assert call[call.index("--sse") + 1] == "AES256"
        assert "--sse-kms-key-id" not in call
        assert "master.key" not in " ".join(call)
        assert "operator.key" not in " ".join(call)

    # KMS SSE: --sse aws:kms --sse-kms-key-id <id>
    fx["aws_log"].unlink()
    kms_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
    res_kms = _run_cmd(
        "bash", INSTALL / "backup.sh",
        "--dir", fx["install"],
        "--backup-dir", backup_root,
        "--key-dir", key_dir,
        "--s3-uri", "s3://boss-enterprise-backups/prod",
        "--s3-kms-key-id", kms_arn,
        "--no-retention",
        env=fx["env"],
    )
    assert res_kms.returncode == 0, res_kms.stderr
    kms_calls = [json.loads(line) for line in fx["aws_log"].read_text().splitlines()]
    assert len(kms_calls) == 3
    for call in kms_calls:
        assert call[call.index("--sse") + 1] == "aws:kms"
        assert call[call.index("--sse-kms-key-id") + 1] == kms_arn


def test_backup_scheduler_s3_uploader_always_sets_sse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from boss_engine.config import Settings
    from boss_engine.services import backup_scheduler as bs

    # Settings default to AES256 SSE.
    default_cfg = Settings(_env_file=None)
    assert default_cfg.backup_s3_sse == "AES256"
    assert default_cfg.backup_s3_kms_key_id is None

    recorded: list[tuple] = []

    class FakeClient:
        def upload_file(self, filename, bucket, key, ExtraArgs=None):
            recorded.append((filename, bucket, key, ExtraArgs))

    fake_boto3 = SimpleNamespace(client=lambda *_a, **_kw: FakeClient())
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    dump = tmp_path / "boss.dump"
    dump.write_bytes(b"PGDMP")

    # Default AES256
    s_aes = SimpleNamespace(
        backup_s3_upload=True,
        s3_bucket="boss-bucket",
        s3_endpoint=None,
        s3_access_key_id="ak",
        s3_secret_access_key="sk",
        s3_region="us-east-1",
        backup_s3_sse="AES256",
        backup_s3_kms_key_id=None,
    )
    uploader = bs.s3_uploader(s_aes)
    assert uploader is not None
    uploader(dump, "boss-backups/boss.dump")
    assert recorded[-1][3] == {"ServerSideEncryption": "AES256"}

    # KMS key configured -> aws:kms + SSEKMSKeyId
    kms_id = "alias/boss-backups"
    s_kms = SimpleNamespace(**{**s_aes.__dict__, "backup_s3_kms_key_id": kms_id})
    kms_uploader = bs.s3_uploader(s_kms)
    assert kms_uploader is not None
    kms_uploader(dump, "boss-backups/boss.dump")
    assert recorded[-1][3] == {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": kms_id}
