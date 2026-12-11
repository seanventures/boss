"""The Vigil store: local and S3 backends, keys that cannot leave their folder, the manifest
(BOSSAPP-1675; DESIGN §4.2). No database, no network: S3 is a fake client with boto3's shapes."""
from __future__ import annotations

import io
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from boss_engine.vigil.store import (BadKey, LocalStore, NotFound, RunFolder, StoreError,
                                     check_prefix, file_path, join, prefix_of_uri, read_manifest,
                                     run_prefix, store_for_uri, store_from_settings)
from boss_engine.vigil.store.manifest import folder_checksum
from boss_engine.vigil.store.s3 import S3Store

PREFIX = run_prefix("org_boss", "vt_task1", "20261201T0000Z-20261208T0000Z", "vr_abc")
T0 = datetime(2026, 12, 8, tzinfo=timezone.utc)


# ── keys ────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", ["../x", "/etc/passwd", "a/../b", "a\\b", "", "a//b", "./a",
                                 "a/..", "x\x00y", "a/b/c/d/e/f/g"])
def test_a_file_path_never_leaves_its_folder(bad):
    with pytest.raises(BadKey):
        file_path(bad)


@pytest.mark.parametrize("bad", ["..", "a/b", "", "-x", "a b", "x" * 200, ".hidden"])
def test_a_folder_level_is_an_id(bad):
    with pytest.raises(BadKey):
        run_prefix(bad, "t", "p", "r")


def test_the_layout_is_org_task_period_run():
    assert PREFIX == "org_boss/vt_task1/20261201T0000Z-20261208T0000Z/vr_abc"
    assert check_prefix(PREFIX) == PREFIX
    assert join(PREFIX, "report/v1.html") == PREFIX + "/report/v1.html"
    with pytest.raises(BadKey):
        check_prefix("org_boss/vt_task1/vr_abc")


# ── local ───────────────────────────────────────────────────────────────────────────────────

def test_local_put_get_list_delete(tmp_path):
    store = LocalStore(tmp_path / "vigil")
    stored = store.put(join(PREFIX, "findings.jsonl"), b'{"a":1}\n' * 10_000)
    assert stored.bytes == 80_000 and len(stored.sha256) == 64
    store.put(join(PREFIX, "collect/us-east-1/latency.parquet"), io.BytesIO(b"PAR1"))
    store.put(join(PREFIX, "report/v1.md"), iter([b"# Report", b"\n"]))
    assert b"".join(store.get(join(PREFIX, "findings.jsonl"))) == b'{"a":1}\n' * 10_000
    assert store.read(join(PREFIX, "report/v1.md")) == b"# Report\n"
    assert [x.key.rsplit("/", 1)[-1] for x in store.list(PREFIX)] == [
        "latency.parquet", "findings.jsonl", "v1.md"]
    assert store.exists(join(PREFIX, "report/v1.md"))
    assert store.delete_folder(PREFIX) == 3
    assert store.list(PREFIX) == [] and not store.exists(join(PREFIX, "report/v1.md"))
    # The empty org/task/period folders went too, the root stays.
    assert (tmp_path / "vigil").is_dir() and not (tmp_path / "vigil" / "org_boss").exists()
    # Idempotent: a folder already gone deletes nothing and does not fail.
    assert store.delete_folder(PREFIX) == 0
    with pytest.raises(NotFound):
        store.get(join(PREFIX, "report/v1.md"))


def test_local_writes_are_owner_only_and_leave_no_temp_files(tmp_path):
    old = os.umask(0o022)
    try:
        store = LocalStore(tmp_path / "vigil")
        store.put(join(PREFIX, "report/v1.html"), b"<p>x</p>")
    finally:
        os.umask(old)
    root = tmp_path / "vigil"
    f = root / PREFIX / "report" / "v1.html"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    for d in [root, root / "org_boss", root / PREFIX, root / PREFIX / "report"]:
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d
    assert not [p for p in root.rglob(".tmp-*")]


def test_a_failed_write_leaves_the_old_file_whole(tmp_path):
    store = LocalStore(tmp_path)
    key = join(PREFIX, "health.json")
    store.put(key, b"old")

    def broken():
        yield b"new-half"
        raise RuntimeError("source died")

    with pytest.raises(RuntimeError):
        store.put(key, broken())
    assert store.read(key) == b"old"
    assert not list(tmp_path.rglob(".tmp-*"))


def test_a_planted_symlink_cannot_reach_outside_the_root(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "vigil"
    store = LocalStore(root)
    store.put(join(PREFIX, "a.json"), b"{}")
    (root / PREFIX / "evil").symlink_to(outside)
    with pytest.raises(BadKey):
        store.put(join(PREFIX, "evil/x.json"), b"{}")
    with pytest.raises(BadKey):
        store.get(join(PREFIX, "evil/x.json"))
    assert not list(outside.iterdir())
    # Listing never follows it either.
    (outside / "secret.txt").write_text("no")
    assert [x.key.rsplit("/", 1)[-1] for x in store.list(PREFIX)] == ["a.json"]


def test_local_health_probe(tmp_path):
    out = LocalStore(tmp_path / "v").health()
    assert out["ok"] is True and out["backend"] == "local" and out["free_bytes"] > 0
    assert not list((tmp_path / "v").rglob("probe-*"))


# ── manifest ────────────────────────────────────────────────────────────────────────────────

def test_a_sealed_folder_records_every_file_with_its_checksum(tmp_path):
    store = LocalStore(tmp_path)
    folder = RunFolder(store, PREFIX, run_id="vr_abc", org_id="org_boss", task_id="vt_task1",
                       period="20261201T0000Z-20261208T0000Z", created_at=T0,
                       expires_at=T0 + timedelta(days=21))
    folder.put("findings.jsonl", b"{}\n")
    folder.put_json("health.json", {"fleet": 93})
    folder.put("findings.jsonl", b"{}\n{}\n")          # rewritten: one entry, the new one
    with pytest.raises(StoreError):
        folder.put("manifest.json", b"{}")
    manifest = folder.seal()
    with pytest.raises(StoreError):
        folder.put("late.json", b"{}")
    back = read_manifest(store, PREFIX)
    assert [f["path"] for f in back.as_dict()["files"]] == ["findings.jsonl", "health.json"]
    assert back.checksum == manifest.checksum == folder_checksum(manifest.files)
    assert back.entry("findings.jsonl")["bytes"] == 6
    raw = json.loads(store.read(join(PREFIX, "manifest.json")))
    assert raw["expires_at"] == "2026-12-29T00:00:00Z" and raw["key_id"] is None
    assert raw["format"] == "vigil.manifest.v1" and raw["file_count"] == 2
    # The checksum moves when any file does.
    other = dict(manifest.files[0], sha256="0" * 64)
    assert folder_checksum([other, manifest.files[1]]) != manifest.checksum


# ── S3 (a fake client with boto3's shapes) ──────────────────────────────────────────────────

class _ClientError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.response = {"Error": {"Code": code, "Message": message}}


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[dict] = []

    def put_object(self, Bucket, Key, Body, **extra):
        self.objects[Key] = bytes(Body)
        self.puts.append({"Key": Key, **extra})
        self.when = getattr(self, "when", {})
        self.when[Key] = datetime(2026, 1, 1, tzinfo=timezone.utc) if "old" in Key else T0

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise _ClientError("NoSuchKey")
        data = self.objects[Key]
        return {"Body": SimpleNamespace(iter_chunks=lambda n: (data[i:i + n] for i in range(0, len(data), n)),
                                        close=lambda: None)}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise _ClientError("404")
        return {"ContentLength": len(self.objects[Key])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start:start + 2]                    # tiny pages: pagination is exercised
        more = start + 2 < len(keys)
        return {"Contents": [{"Key": k, "Size": len(self.objects[k]),
                              "LastModified": self.when[k]} for k in page],
                "IsTruncated": more, "NextContinuationToken": str(start + 2) if more else None}

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.objects.pop(o["Key"], None)
        return {}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)


def test_s3_put_get_list_delete_under_the_vigil_prefix():
    fake = FakeS3()
    store = S3Store(bucket="boss-data", client=fake, prefix="vigil", sse="AES256")
    for name in ("a.json", "b.json", "report/v1.html", "rca/p1.json", "z.jsonl"):
        store.put(join(PREFIX, name), name.encode())
    assert all(k.startswith("vigil/org_boss/") for k in fake.objects)
    assert all(p["ServerSideEncryption"] == "AES256" for p in fake.puts)
    assert b"".join(store.get(join(PREFIX, "report/v1.html"))) == b"report/v1.html"
    listed = store.list(PREFIX)
    assert len(listed) == 5 and listed[0].key == join(PREFIX, "a.json")
    assert store.exists(join(PREFIX, "a.json")) and not store.exists(join(PREFIX, "nope.json"))
    with pytest.raises(NotFound):
        store.get(join(PREFIX, "nope.json"))
    uri = store.uri(PREFIX)
    assert uri == f"s3://boss-data/vigil/{PREFIX}"
    assert store.delete_folder(PREFIX) == 5 and fake.objects == {}
    assert store.delete_folder(PREFIX) == 0
    assert store.health()["ok"] is True and fake.objects == {}


def test_s3_errors_name_the_code_never_the_message():
    class Leaky(FakeS3):
        def put_object(self, **_k):
            raise _ClientError("AccessDenied", "key AKIAEXAMPLESECRET1234 refused for wJalrXUtnF")

    store = S3Store(bucket="boss-data", client=Leaky(), prefix="vigil")
    with pytest.raises(StoreError) as caught:
        store.put(join(PREFIX, "a.json"), b"x")
    assert "AccessDenied" in str(caught.value)
    assert "AKIA" not in str(caught.value) and "wJalr" not in str(caught.value)
    probe = store.health()
    assert probe["ok"] is False and "AKIA" not in json.dumps(probe)


def test_a_uri_names_its_backend_and_folder():
    assert prefix_of_uri(f"vigil+local:{PREFIX}") == ("local", PREFIX)
    assert prefix_of_uri(f"s3://boss-data/vigil/{PREFIX}") == ("s3", PREFIX)
    for bad in ("file:///etc", f"vigil+local:../{PREFIX}", "s3://b/x"):
        with pytest.raises(BadKey):
            prefix_of_uri(bad)


def test_the_store_comes_from_settings(tmp_path):
    local = SimpleNamespace(vigil_store="local", vigil_root_path=tmp_path)
    store = store_from_settings(local)
    assert isinstance(store, LocalStore)
    found, prefix = store_for_uri(local, f"vigil+local:{PREFIX}")
    assert prefix == PREFIX and found.backend == "local"
    with pytest.raises(StoreError):
        store_for_uri(local, f"s3://boss-data/vigil/{PREFIX}")       # another backend: refused
    with pytest.raises(StoreError):
        store_from_settings(SimpleNamespace(vigil_store="s3", s3_bucket=""))
    with pytest.raises(StoreError):
        store_from_settings(SimpleNamespace(vigil_store="ftp"))
    s3 = store_from_settings(SimpleNamespace(
        vigil_store="s3", s3_bucket="boss-data", s3_endpoint="http://minio:9000",
        s3_access_key_id="x", s3_secret_access_key="y", s3_region=None,
        vigil_s3_prefix="vigil", vigil_s3_sse=""))
    assert s3.backend == "s3" and s3.uri(PREFIX) == f"s3://boss-data/vigil/{PREFIX}"


def test_the_default_root_is_beside_the_artifacts_and_not_in_them():
    from boss_engine.config import Settings

    s = Settings()
    assert s.vigil_root_path.name == "vigil"
    assert s.artifact_root not in [s.vigil_root_path, *s.vigil_root_path.parents]
    assert Settings(BOSS_VIGIL_ROOT="/var/lib/boss/vigil").vigil_root_path == Path(
        "/var/lib/boss/vigil").resolve()


def test_folders_and_sizes_for_the_orphan_sweep(tmp_path):
    store = LocalStore(tmp_path)
    other = run_prefix("org_boss", "vt_task1", "20261201T0000Z-20261208T0000Z", "vr_old")
    store.put(join(PREFIX, "a.json"), b"12345")
    store.put(join(other, "report/v1.md"), b"x")
    old = (T0 - timedelta(days=200)).timestamp()
    for f in (tmp_path / other).rglob("*"):
        os.utime(f, (old, old))
    os.utime(tmp_path / other, (old, old))
    store.health()                                       # _health/ is never a run folder
    found = dict(store.folders())
    assert set(found) == {PREFIX, other}
    assert found[other] == pytest.approx(old) and found[PREFIX] > old
    assert store.size(join(PREFIX, "a.json")) == 5
    with pytest.raises(NotFound):
        store.size(join(PREFIX, "nope.json"))

    fake = FakeS3()
    s3 = S3Store(bucket="boss-data", client=fake, prefix="vigil")
    old_prefix = run_prefix("org_boss", "vt_task1", "p1", "vr_old1")
    for key in (join(PREFIX, "a.json"), join(PREFIX, "b/c.json"), join(old_prefix, "x.json")):
        s3.put(key, b"abc")
    s3.put("_health/probe-1", b"x")
    got = dict(s3.folders())
    assert set(got) == {PREFIX, old_prefix}
    assert got[old_prefix] < got[PREFIX]
    assert s3.size(join(PREFIX, "a.json")) == 3
