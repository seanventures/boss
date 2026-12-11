"""The Vigil store: one folder of files per run, on a local volume or an S3-compatible bucket
(BOSSAPP-1675; DESIGN §4).

    store = store_from_settings(settings)
    folder = RunFolder(store, run_prefix(org, task, period, run_id), …)
    folder.put("findings.jsonl", data); folder.seal()        # manifest.json last
    for chunk in store.get(join(prefix, "report/v1.html")): …

Every API worker process and the worker reach the same store (a shared volume, or the bucket), so
no file belongs to one process. Nothing here prints or returns a credential.
"""
from __future__ import annotations

from typing import Any, Optional

from .base import (BadKey, Listed, NotFound, Stored, StoreError, VigilStore, check_prefix,
                   file_path, join, part, run_prefix)
from .local import LocalStore
from .manifest import Manifest, RunFolder
from .manifest import read as read_manifest

__all__ = [
    "BadKey", "Listed", "LocalStore", "Manifest", "NotFound", "RunFolder", "Stored", "StoreError",
    "VigilStore", "check_prefix", "file_path", "join", "part", "read_manifest", "run_prefix",
    "store_from_settings", "store_for_uri", "prefix_of_uri",
]

BACKENDS = ("local", "s3")


def backend_of(settings: Any) -> str:
    value = str(getattr(settings, "vigil_store", "local") or "local").strip().lower()
    if value not in BACKENDS:
        raise StoreError(f"BOSS_VIGIL_STORE is {value!r}; it is local or s3")
    return value


def store_from_settings(settings: Any) -> VigilStore:
    """The configured store. `s3` needs S3_BUCKET (the same settings workspace snapshots use)."""
    if backend_of(settings) == "local":
        root = getattr(settings, "vigil_root_path", None)
        if root is None:
            raise StoreError("no Vigil store root is configured (BOSS_VIGIL_ROOT)")
        return LocalStore(root)
    from ...services.object_store import ObjectStoreError, S3ObjectStore
    from .s3 import S3Store

    bucket = str(getattr(settings, "s3_bucket", None) or "").strip()
    if not bucket:
        raise StoreError("BOSS_VIGIL_STORE=s3 needs S3_BUCKET (and S3_ENDPOINT for MinIO)")
    try:
        holder = S3ObjectStore(
            bucket=bucket, endpoint=getattr(settings, "s3_endpoint", None),
            access_key_id=getattr(settings, "s3_access_key_id", None),
            secret_access_key=getattr(settings, "s3_secret_access_key", None),
            region=getattr(settings, "s3_region", None))
    except ObjectStoreError as error:
        raise StoreError(str(error)) from None
    return S3Store(bucket=bucket, client=_LazyClient(holder),
                   prefix=getattr(settings, "vigil_s3_prefix", "vigil"),
                   sse=getattr(settings, "vigil_s3_sse", ""))


class _LazyClient:
    """boto3 is imported on the first call, not when the store is made (a health probe of a local
    install never loads it)."""

    def __init__(self, holder: Any) -> None:
        self._holder = holder

    def __getattr__(self, name: str) -> Any:
        return getattr(self._holder.client(), name)


def prefix_of_uri(uri: str) -> tuple[str, str]:
    """(backend, run folder prefix) of an index URI (`vigil+local:<prefix>`,
    `s3://<bucket>/[<vigil prefix>/]<prefix>`)."""
    text = str(uri or "")
    if text.startswith("vigil+local:"):
        return "local", check_prefix(text[len("vigil+local:"):])
    if text.startswith("s3://"):
        rest = text[len("s3://"):].split("/")
        if len(rest) < 5:
            raise BadKey("an s3 run folder URI is s3://<bucket>/…/<org>/<task>/<period>/<run>")
        return "s3", check_prefix("/".join(rest[-4:]))
    raise BadKey("unknown Vigil store URI")


def store_for_uri(settings: Any, uri: str, *, store: Optional[VigilStore] = None
                  ) -> tuple[VigilStore, str]:
    """The store that holds `uri`'s folder, and the folder. Refuses a URI of another backend than
    the configured one (a folder written before the install moved stores must be moved too, never
    silently skipped as gone)."""
    backend, prefix = prefix_of_uri(uri)
    chosen = store or store_from_settings(settings)
    if chosen.backend != backend:
        raise StoreError(f"the run folder is on the {backend} store; this install uses "
                         f"{chosen.backend}")
    if backend == "s3" and chosen.uri(prefix) != uri:
        raise StoreError("the run folder is in another bucket or prefix than this install uses")
    return chosen, prefix
