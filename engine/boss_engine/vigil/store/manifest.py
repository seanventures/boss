"""manifest.json: what a run folder holds (BOSSAPP-1675; DESIGN §4.2, §4.4).

Written last, after every file of the run, so a folder with a manifest is a complete one. It
records each file's path, sha256 and size, when the folder was made and when retention deletes
it, and `key_id`: the data key that will encrypt the files in P2 (None until then). The folder's
checksum is the sha256 of the sorted (path, sha256, bytes) lines, so it changes when any file
does; the index row (vigil_runs.checksum) keeps it, and the retention sweeper records it in the
deletion's audit event. The manifest carries no content.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from .base import Body, StoreError, VigilStore, check_prefix, file_path, join

FORMAT = "vigil.manifest.v1"
NAME = "manifest.json"
#: A manifest is small; anything bigger is not one.
MAX_BYTES = 4 * 1024 * 1024


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def folder_checksum(files: list[dict]) -> str:
    lines = "".join(f"{f['path']}\t{f['sha256']}\t{int(f['bytes'])}\n"
                    for f in sorted(files, key=lambda f: f["path"]))
    return hashlib.sha256(lines.encode()).hexdigest()


@dataclass
class Manifest:
    run_id: str
    org_id: str
    task_id: str
    period: str
    created_at: str
    expires_at: str
    files: list[dict] = field(default_factory=list)
    key_id: Optional[str] = None
    format: str = FORMAT

    @property
    def checksum(self) -> str:
        return folder_checksum(self.files)

    @property
    def bytes(self) -> int:
        return sum(int(f["bytes"]) for f in self.files)

    def as_dict(self) -> dict[str, Any]:
        return {"format": self.format, "run_id": self.run_id, "org_id": self.org_id,
                "task_id": self.task_id, "period": self.period, "created_at": self.created_at,
                "expires_at": self.expires_at, "key_id": self.key_id,
                "files": sorted(self.files, key=lambda f: f["path"]),
                "file_count": len(self.files), "bytes": self.bytes, "checksum": self.checksum}

    def entry(self, path: str) -> Optional[dict]:
        return next((f for f in self.files if f["path"] == path), None)


class RunFolder:
    """Writes one run's folder: each `put` records the file, `seal` writes the manifest."""

    def __init__(self, store: VigilStore, prefix: str, *, run_id: str, org_id: str, task_id: str,
                 period: str, created_at: datetime, expires_at: datetime,
                 key_id: Optional[str] = None) -> None:
        self.store = store
        self.prefix = check_prefix(prefix)
        self.manifest = Manifest(run_id=run_id, org_id=org_id, task_id=task_id, period=period,
                                 created_at=_iso(created_at), expires_at=_iso(expires_at),
                                 key_id=key_id)
        self.sealed = False

    def put(self, path: str, body: Body) -> dict:
        rel = file_path(path)
        if rel == NAME:
            raise StoreError("manifest.json is written by seal(), not put()")
        if self.sealed:
            raise StoreError("the run folder is sealed; a new version is a new run")
        stored = self.store.put(join(self.prefix, rel), body)
        entry = {"path": rel, "sha256": stored.sha256, "bytes": stored.bytes}
        self.manifest.files = [f for f in self.manifest.files if f["path"] != rel] + [entry]
        return entry

    def put_json(self, path: str, value: Any) -> dict:
        return self.put(path, json.dumps(value, sort_keys=True, separators=(",", ":")).encode())

    def seal(self) -> Manifest:
        body = json.dumps(self.manifest.as_dict(), indent=1, sort_keys=True).encode()
        self.store.put(join(self.prefix, NAME), body)
        self.sealed = True
        return self.manifest


def read(store: VigilStore, prefix: str) -> Manifest:
    raw = store.read(join(prefix, NAME), limit=MAX_BYTES)
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise StoreError("the run's manifest is not valid JSON") from error
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise StoreError("the run's manifest has an unknown format")
    files = [{"path": file_path(f["path"]), "sha256": str(f["sha256"]), "bytes": int(f["bytes"])}
             for f in data.get("files") or []]
    return Manifest(run_id=str(data["run_id"]), org_id=str(data["org_id"]),
                    task_id=str(data["task_id"]), period=str(data["period"]),
                    created_at=str(data["created_at"]), expires_at=str(data["expires_at"]),
                    files=files, key_id=data.get("key_id"))
