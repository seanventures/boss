"""The Vigil store on an S3-compatible bucket (S3, MinIO, …), for installs with several API hosts
(BOSSAPP-1675; DESIGN §4.2).

It reuses BOSS's own object-store settings and credential handling (services/object_store.py:
S3_ENDPOINT, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY, S3_BUCKET, S3_REGION; path-style, bounded
retries) and keeps Vigil's folders under BOSS_VIGIL_S3_PREFIX (default `vigil/`). A put is one
PutObject (atomic in S3: a reader sees the old object or the new one), with the server-side
encryption BOSS_VIGIL_S3_SSE asks for. Errors name the operation and the S3 error code only:
never an endpoint credential, never a presigned URL (the API streams files itself).
"""
from __future__ import annotations

import hashlib
import uuid
from typing import Any, Iterator, Optional

from .base import (CHUNK, BadKey, Body, Listed, NotFound, Stored, StoreError, check_prefix,
                   chunks, file_path)
from .local import _check_key

_MISSING = ("404", "NoSuchKey", "NotFound")


def _code(error: Exception) -> str:
    response = getattr(error, "response", None) or {}
    return str((response.get("Error") or {}).get("Code") or type(error).__name__)


class S3Store:
    backend = "s3"

    def __init__(self, *, bucket: str, client: Any, prefix: str = "vigil", sse: str = "") -> None:
        self.bucket = bucket
        self._client = client
        clean = str(prefix or "").strip("/")
        if clean:
            _check_key(clean)
        self.prefix = clean
        self.sse = str(sse or "").strip()

    def _key(self, key: str) -> str:
        _check_key(key)
        return f"{self.prefix}/{key}" if self.prefix else key

    def _fail(self, what: str, error: Exception) -> StoreError:
        if _code(error) in _MISSING:
            return NotFound("no such file in the Vigil store")
        return StoreError(f"the Vigil store could not {what} ({_code(error)})")

    def put(self, key: str, body: Body) -> Stored:
        full = self._key(key)
        data = bytearray()
        for block in chunks(body):
            data += block
        extra = {"ServerSideEncryption": self.sse} if self.sse else {}
        try:
            self._client.put_object(Bucket=self.bucket, Key=full, Body=bytes(data), **extra)
        except Exception as error:  # noqa: BLE001 — boto/network errors, phrased once
            raise self._fail("write a file", error) from None
        return Stored(key=key, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())

    def get(self, key: str) -> Iterator[bytes]:
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=self._key(key))
        except BadKey:
            raise
        except Exception as error:  # noqa: BLE001
            raise self._fail("read a file", error) from None
        body = response["Body"]

        def stream() -> Iterator[bytes]:
            try:
                reader = getattr(body, "iter_chunks", None)
                if callable(reader):
                    yield from (bytes(b) for b in reader(CHUNK) if b)
                else:
                    while True:
                        block = body.read(CHUNK)
                        if not block:
                            return
                        yield bytes(block)
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()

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
            self._client.head_object(Bucket=self.bucket, Key=self._key(key))
            return True
        except BadKey:
            return False
        except Exception as error:  # noqa: BLE001
            if _code(error) in _MISSING:
                return False
            raise self._fail("check a file", error) from None

    def _objects(self, prefix: str, sub: str = "") -> list[dict]:
        full = self._key(check_prefix(prefix)) + "/" + (file_path(sub) + "/" if sub else "")
        out: list[dict] = []
        token = None
        try:
            while True:
                args = {"Bucket": self.bucket, "Prefix": full}
                if token:
                    args["ContinuationToken"] = token
                page = self._client.list_objects_v2(**args)
                out.extend(page.get("Contents") or [])
                if not page.get("IsTruncated"):
                    return out
                token = page.get("NextContinuationToken")
        except Exception as error:  # noqa: BLE001
            raise self._fail("list a run folder", error) from None

    def list(self, prefix: str, sub: str = "") -> list[Listed]:
        cut = len(self.prefix) + 1 if self.prefix else 0
        found = [Listed(key=str(o["Key"])[cut:], bytes=int(o.get("Size") or 0))
                 for o in self._objects(prefix, sub)]
        return sorted(found, key=lambda item: item.key)

    def delete_folder(self, prefix: str) -> int:
        keys = [str(o["Key"]) for o in self._objects(prefix)]
        for start in range(0, len(keys), 1000):
            batch = keys[start:start + 1000]
            try:
                answer = self._client.delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True})
            except Exception as error:  # noqa: BLE001
                raise self._fail("delete a run folder", error) from None
            errors = [e for e in (answer or {}).get("Errors") or []
                      if str(e.get("Code")) not in _MISSING]
            if errors:
                raise StoreError(f"the Vigil store could not delete {len(errors)} file(s) "
                                 f"({errors[0].get('Code')})")
        return len(keys)

    def size(self, key: str) -> int:
        try:
            head = self._client.head_object(Bucket=self.bucket, Key=self._key(key))
        except BadKey:
            raise
        except Exception as error:  # noqa: BLE001
            raise self._fail("check a file", error) from None
        return int(head.get("ContentLength") or 0)

    def folders(self) -> list[tuple[str, float]]:
        """Every run folder under the Vigil prefix with its newest object's time (epoch s)."""
        start = f"{self.prefix}/" if self.prefix else ""
        newest: dict[str, float] = {}
        token = None
        try:
            while True:
                args = {"Bucket": self.bucket, "Prefix": start}
                if token:
                    args["ContinuationToken"] = token
                page = self._client.list_objects_v2(**args)
                for o in page.get("Contents") or []:
                    parts = str(o["Key"])[len(start):].split("/")
                    if len(parts) < 5:
                        continue
                    try:
                        prefix = check_prefix("/".join(parts[:4]))
                    except BadKey:
                        continue
                    when = o.get("LastModified")
                    ts = when.timestamp() if hasattr(when, "timestamp") else float(when or 0)
                    newest[prefix] = max(newest.get(prefix, 0.0), ts)
                if not page.get("IsTruncated"):
                    break
                token = page.get("NextContinuationToken")
        except Exception as error:  # noqa: BLE001
            raise self._fail("list the store", error) from None
        return sorted(newest.items())

    def uri(self, prefix: str) -> str:
        return f"s3://{self.bucket}/{self._key(check_prefix(prefix))}"

    def health(self) -> dict:
        key = f"_health/probe-{uuid.uuid4().hex}"
        out = {"backend": self.backend, "ok": False, "bucket": self.bucket,
               "prefix": self.prefix, "sse": self.sse or None}
        try:
            self.put(key, b"vigil-probe")
            ok = self.read(key) == b"vigil-probe"
            self._client.delete_object(Bucket=self.bucket, Key=self._key(key))
            out["ok"] = ok
        except Exception as error:  # noqa: BLE001 — a probe answers, never raises
            out["error"] = str(error)[:300] if isinstance(error, StoreError) \
                else f"{type(error).__name__} ({_code(error)})"
        return out
