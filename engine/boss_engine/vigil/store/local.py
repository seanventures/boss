"""The Vigil store on a local or shared volume (the default; BOSSAPP-1675).

On an install the root is the `boss_community_vigil` volume, mounted at /var/lib/boss/vigil in
the api and worker containers (scripts/install/community-compose.yml), so every API worker
process and the worker see the same files. It is NOT in the backup archive: a backup must not
keep customer metrics past their retention.

* Atomic writes: a temp file in the target folder, fsync, then rename over the key.
* Restrictive permissions: folders 0700, files 0600 (whatever the process umask).
* Path safety: keys are checked part by part (base.py) and the resolved path must stay under the
  root, so neither `..` nor a planted symlink can reach outside it.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Iterator, Optional

from .base import (CHUNK, MAX_FILE_DEPTH, BadKey, Body, Listed, NotFound, Stored, StoreError,
                   _FILE_PART, check_prefix, chunks, file_path, part)

DIR_MODE = 0o700
FILE_MODE = 0o600
_TMP = ".tmp-"


def _check_key(key: str) -> list[str]:
    parts = str(key or "").split("/")
    if not parts or len(parts) > 4 + MAX_FILE_DEPTH:
        raise BadKey("a store key is a run folder and a file path")
    for p in parts:
        if p in ("", ".", "..") or ".." in p or not _FILE_PART.fullmatch(p):
            raise BadKey(f"the store key has an unsafe part {p[:40]!r}")
    return parts


class LocalStore:
    backend = "local"

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    # ── paths ───────────────────────────────────────────────────────────────────────────────
    def _ensure_root(self) -> Path:
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
            os.chmod(self.root, DIR_MODE)
        except OSError as error:
            raise StoreError(f"the Vigil store root cannot be created: {error.strerror}") from error
        return self.root.resolve()

    def _path(self, key: str) -> Path:
        base = self._ensure_root()
        target = base.joinpath(*_check_key(key))
        resolved = target.resolve()
        if resolved == base or base not in resolved.parents:
            raise BadKey("the store key resolves outside the Vigil store")
        return target

    def _mkdirs(self, folder: Path) -> None:
        base = self.root.resolve()
        missing = []
        cur = folder
        while cur != base and not cur.exists():
            missing.append(cur)
            cur = cur.parent
        for d in reversed(missing):
            try:
                d.mkdir(mode=DIR_MODE)
            except FileExistsError:
                pass
            os.chmod(d, DIR_MODE)

    # ── the interface ───────────────────────────────────────────────────────────────────────
    def put(self, key: str, body: Body) -> Stored:
        target = self._path(key)
        self._mkdirs(target.parent)
        digest, size = hashlib.sha256(), 0
        fd, staging = tempfile.mkstemp(dir=target.parent, prefix=_TMP)
        try:
            os.fchmod(fd, FILE_MODE)
            with os.fdopen(fd, "wb") as out:
                for block in chunks(body):
                    out.write(block)
                    digest.update(block)
                    size += len(block)
                out.flush()
                os.fsync(out.fileno())
            os.replace(staging, target)
        except BaseException:
            try:
                os.unlink(staging)
            except FileNotFoundError:
                pass
            raise
        return Stored(key=key, bytes=size, sha256=digest.hexdigest())

    def get(self, key: str) -> Iterator[bytes]:
        path = self._path(key)
        try:
            handle = open(path, "rb")  # noqa: SIM115 — closed by the generator
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as error:
            raise NotFound("no such file in the Vigil store") from error

        def stream() -> Iterator[bytes]:
            with handle:
                while True:
                    block = handle.read(CHUNK)
                    if not block:
                        return
                    yield block

        return stream()

    def read(self, key: str, *, limit: Optional[int] = None) -> bytes:
        out = bytearray()
        for block in self.get(key):
            out += block
            if limit is not None and len(out) > limit:
                raise StoreError(f"the file is larger than {limit} bytes")
        return bytes(out)

    def exists(self, key: str) -> bool:
        try:
            return self._path(key).is_file()
        except BadKey:
            return False

    def list(self, prefix: str, sub: str = "") -> list[Listed]:
        folder = self._path(check_prefix(prefix))
        if sub:
            folder = folder / file_path(sub)
        if not folder.is_dir():
            return []
        base = self.root.resolve()
        found: list[Listed] = []
        for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for name in filenames:
                full = Path(dirpath, name)
                if name.startswith(_TMP) or full.is_symlink():
                    continue
                rel = full.relative_to(base).as_posix()
                found.append(Listed(key=rel, bytes=full.stat().st_size))
        return sorted(found, key=lambda item: item.key)

    def delete_folder(self, prefix: str) -> int:
        folder = self._path(check_prefix(prefix))
        if not folder.exists():
            return 0
        count = sum(len(files) for _d, _s, files in os.walk(folder, followlinks=False))
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:
            return 0
        except OSError as error:
            raise StoreError(f"the run folder could not be deleted: {error.strerror}") from error
        # Empty period / task / org folders go too, never the root.
        base = self.root.resolve()
        parent = folder.parent
        while parent != base and base in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return count

    def size(self, key: str) -> int:
        """The stored object's size in bytes. Raises NotFound."""
        try:
            return self._path(key).stat().st_size
        except (FileNotFoundError, NotADirectoryError) as error:
            raise NotFound("no such file in the Vigil store") from error

    def folders(self) -> list[tuple[str, float]]:
        """Every run folder on the store with its newest file's time (epoch seconds), for the
        orphan sweep. Never follows a symlink."""
        base = self.root.resolve() if self.root.exists() else None
        if base is None:
            return []
        out: list[tuple[str, float]] = []

        def levels(folder: Path, depth: int, parts: list[str]) -> None:
            try:
                entries = list(os.scandir(folder))
            except OSError:
                return
            for e in entries:
                if not e.is_dir(follow_symlinks=False):
                    continue
                try:
                    part(e.name)
                except BadKey:
                    continue
                if depth < 3:
                    levels(Path(e.path), depth + 1, parts + [e.name])
                    continue
                newest = e.stat(follow_symlinks=False).st_mtime
                for dirpath, dirnames, filenames in os.walk(e.path, followlinks=False):
                    for name in filenames:
                        try:
                            newest = max(newest, os.lstat(os.path.join(dirpath, name)).st_mtime)
                        except OSError:
                            pass
                out.append(("/".join(parts + [e.name]), newest))

        levels(base, 0, [])
        return sorted(out)

    def uri(self, prefix: str) -> str:
        return f"vigil+local:{check_prefix(prefix)}"

    def health(self) -> dict:
        key = f"_health/probe-{uuid.uuid4().hex}"
        out = {"backend": self.backend, "ok": False}
        try:
            stored = self.put(key, b"vigil-probe")
            ok = self.read(key) == b"vigil-probe" and stored.bytes == 11
            self._path(key).unlink(missing_ok=True)
            usage = shutil.disk_usage(self.root)
            out.update(ok=ok, free_bytes=usage.free, total_bytes=usage.total)
        except Exception as error:  # noqa: BLE001 — a probe answers, never raises
            out["error"] = f"{type(error).__name__}: {error}"[:300]
        return out
