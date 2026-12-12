"""The Vigil store's interface, its keys and its errors (BOSSAPP-1675; DESIGN §4.2).

One folder per run:  <org>/<task>/<period>/<run-id>/...  (manifest.json, scope.json, collect/…,
findings.jsonl, report/v1.html, rca/<problem>.json …). Every key is built from parts that are
checked here, never joined from raw input: a part is a short id-like token, a file path inside a
run folder is '/'-separated parts with no '.', '..', leading '/' or backslash. Both backends
(local.py, s3.py) refuse anything else before they touch a path or a bucket.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import BinaryIO, Iterable, Iterator, Optional, Protocol, Union, runtime_checkable

#: One folder level: an org, task, period or run id.
_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
#: One component of a file path inside a run folder.
_FILE_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
MAX_FILE_DEPTH = 6
CHUNK = 64 * 1024

Body = Union[bytes, bytearray, memoryview, BinaryIO, Iterable[bytes]]


class StoreError(RuntimeError):
    """The store could not do what was asked, in words for the operator (never a secret)."""


class NotFound(StoreError, LookupError):
    """No object at that key (expired, deleted, or never written)."""


class BadKey(StoreError, ValueError):
    """A key or path part that could leave its folder, or is not an id."""


def part(value: object, what: str = "part") -> str:
    """One folder level, checked: `org_boss`, `vt_12ab`, `2026-W49`, `vr_9f…`."""
    text = str(value or "")
    if not _PART.fullmatch(text) or ".." in text:
        raise BadKey(f"the {what} {text[:60]!r} is not a safe store name")
    return text


def file_path(path: object) -> str:
    """A file's path inside a run folder (`report/v1.html`), checked part by part."""
    text = str(path or "")
    if not text or text.startswith("/") or "\\" in text or "\x00" in text:
        raise BadKey(f"the file path {text[:80]!r} must be relative and '/'-separated")
    parts = text.split("/")
    if len(parts) > MAX_FILE_DEPTH:
        raise BadKey(f"the file path {text[:80]!r} is deeper than {MAX_FILE_DEPTH} levels")
    for p in parts:
        if p in ("", ".", "..") or not _FILE_PART.fullmatch(p) or ".." in p:
            raise BadKey(f"the file path {text[:80]!r} has an unsafe part {p[:40]!r}")
    return text


def run_prefix(org_id: object, task_id: object, period: object, run_id: object) -> str:
    """The run's folder: <org>/<task>/<period>/<run-id> (DESIGN §4.2)."""
    return "/".join((part(org_id, "org"), part(task_id, "task"), part(period, "period"),
                     part(run_id, "run id")))


def check_prefix(prefix: object) -> str:
    """A run folder key as stored in the index: exactly four checked levels."""
    parts = str(prefix or "").split("/")
    if len(parts) != 4:
        raise BadKey("a run folder is <org>/<task>/<period>/<run-id>")
    return run_prefix(*parts)


def join(prefix: str, path: str) -> str:
    return f"{check_prefix(prefix)}/{file_path(path)}"


def chunks(body: Body) -> Iterator[bytes]:
    """The body as byte chunks, whatever form it came in."""
    if isinstance(body, (bytes, bytearray, memoryview)):
        data = bytes(body)
        for i in range(0, len(data), CHUNK):
            yield data[i:i + CHUNK]
        return
    read = getattr(body, "read", None)
    if callable(read):
        while True:
            block = read(CHUNK)
            if not block:
                return
            yield bytes(block)
    for block in body:  # an iterable of byte chunks
        if block:
            yield bytes(block)


@dataclass(frozen=True)
class Stored:
    """What a put wrote: its key, size and sha256."""
    key: str
    bytes: int
    sha256: str


@dataclass(frozen=True)
class Listed:
    key: str
    bytes: int


@runtime_checkable
class VigilStore(Protocol):
    """Both backends. Keys are run-folder keys (`run_prefix`) plus a checked file path."""

    #: 'local' or 's3'
    backend: str

    def put(self, key: str, body: Body) -> Stored:
        """Write the whole object atomically (a reader never sees half of it)."""

    def get(self, key: str) -> Iterator[bytes]:
        """Stream the object in chunks. Raises NotFound."""

    def read(self, key: str, *, limit: Optional[int] = None) -> bytes:
        """The whole object (small files: manifests, JSON)."""

    def exists(self, key: str) -> bool: ...

    def list(self, prefix: str, sub: str = "") -> list[Listed]:
        """Every object under a run folder (or only under ``sub`` inside it), sorted by key."""

    def delete_folder(self, prefix: str) -> int:
        """Delete a run folder and everything in it. Returns how many objects went; 0 when it
        was already gone (idempotent)."""

    def size(self, key: str) -> int:
        """The stored object's size in bytes. Raises NotFound."""

    def folders(self) -> list[tuple[str, float]]:
        """Every run folder on the store and its newest file's time (epoch seconds)."""

    def uri(self, prefix: str) -> str:
        """The folder's URI for the index (`vigil+local:<prefix>`, `s3://bucket/<key>`), never
        a host path and never a credential."""

    def health(self) -> dict:
        """Write, read back and delete a probe object. {ok, backend, …}; never raises."""
