"""Unit tests for the MinIO/S3 BlobStore and the 32 KB offload helper."""

from __future__ import annotations

import asyncio
import hashlib
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from helix.tools.blob import MAX_INLINE_BYTES, BlobStore, maybe_offload
from helix.worker.__main__ import _upload_artifact


class FakeS3:
    """In-memory stand-in for a boto3 S3 client."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, dict[str, str]]] = {}
        self.buckets: set[str] = set()
        self.tags: dict[str, str] = {}

    def list_buckets(self) -> dict[str, Any]:
        return {"Buckets": [{"Name": b} for b in sorted(self.buckets)]}

    def create_bucket(self, *, Bucket: str) -> None:
        self.buckets.add(Bucket)

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        Metadata: dict[str, str] | None = None,
        Tagging: str = "",
    ) -> None:
        self.objects[(Bucket, Key)] = (Body, Metadata or {})
        self.tags[Key] = Tagging

    def generate_presigned_url(self, op: str, *, Params: dict[str, str], ExpiresIn: int) -> str:
        return f"https://minio.local/{Params['Bucket']}/{Params['Key']}?op={op}&exp={ExpiresIn}"


def _store() -> tuple[BlobStore, FakeS3]:
    fake = FakeS3()
    return BlobStore(fake, bucket="helix-blobs"), fake


# ── put / presign ─────────────────────────────────────────────────────────────


async def test_put_uses_dated_span_key_and_returns_uri() -> None:
    store, fake = _store()
    now = datetime(2026, 6, 14, 9, 30, 0)
    uri = await store.put(b"hello", "span-abc", now=now)
    assert uri == "s3://helix-blobs/2026/06/14/span-abc.bin"
    assert ("helix-blobs", "2026/06/14/span-abc.bin") in fake.objects


async def test_put_writes_sha256_metadata() -> None:
    store, fake = _store()
    data = b"some payload"
    uri = await store.put(data, "span-1")
    _, meta = fake.objects[("helix-blobs", uri.split("helix-blobs/")[1])]
    assert meta["sha256"] == hashlib.sha256(data).hexdigest()


async def test_only_span_payloads_get_the_expiration_tag() -> None:
    store, fake = _store()
    await store.put(b"span", "span-1", now=datetime(2026, 6, 14, 9, 30, 0))
    await store.put_artifact(b"artifact", "2b7b1bf8-8350-57ea-ab6b-518ddfaec130")
    assert fake.tags == {
        "2026/06/14/span-1.bin": "helix-retention=span-payload",
        "artifacts/2b7b1bf8-8350-57ea-ab6b-518ddfaec130.tar.gz": "",
    }


async def test_cancelled_upload_waits_for_io_and_cannot_overwrite_its_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = "2b7b1bf8-8350-57ea-ab6b-518ddfaec130"
    old_dir = tmp_path / f"{job_id}.{'a' * 32}"
    new_dir = tmp_path / f"{job_id}.{'b' * 32}"
    for path in (old_dir, new_dir):
        path.mkdir()
        (path / "model.bin").write_text(path.name)
    started, finish, stored = threading.Event(), threading.Event(), threading.Event()

    class SlowS3(FakeS3):
        puts: list[str] = []

        def put_object(self, *, Key: str, **kwargs: Any) -> None:
            first = not self.puts
            self.puts.append(Key)
            if first:
                started.set()
                assert finish.wait(5)
            super().put_object(Key=Key, **kwargs)
            if first:
                stored.set()

    fake = SlowS3()
    monkeypatch.setattr(BlobStore, "from_env", lambda: BlobStore(fake))
    old = asyncio.create_task(_upload_artifact(str(old_dir), job_id))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        old.cancel()
        uri = await _upload_artifact(str(new_dir), job_id)
        assert uri is not None
        replacement = fake.objects[("helix-blobs", fake.puts[1])]
        stayed_pending = not old.done()
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await old
        assert await asyncio.to_thread(stored.wait, 2)

    assert (stayed_pending, fake.puts) == (
        True,
        [f"artifacts/{old_dir.name}.tar.gz", f"artifacts/{new_dir.name}.tar.gz"],
    )
    assert fake.objects[("helix-blobs", fake.puts[1])] == replacement


def test_presign_get_returns_url_for_uri() -> None:
    store, _ = _store()
    url = store.presign_get("s3://helix-blobs/2026/06/14/span-abc.bin")
    assert "helix-blobs/2026/06/14/span-abc.bin" in url


# ── ensure_buckets ────────────────────────────────────────────────────────────


async def test_ensure_buckets_is_idempotent() -> None:
    store, fake = _store()
    await store.ensure_buckets()
    assert {"helix-blobs", "helix-datasets", "helix-evals"} <= fake.buckets
    await store.ensure_buckets()  # second call must not raise
    assert {"helix-blobs", "helix-datasets", "helix-evals"} <= fake.buckets


# ── maybe_offload ─────────────────────────────────────────────────────────────


async def test_maybe_offload_inlines_small_payload() -> None:
    store, _ = _store()
    attrs: dict[str, Any] = {}
    await maybe_offload(attrs, "prompt", "short", store, "span-1")
    assert attrs == {"prompt": "short"}


async def test_maybe_offload_offloads_large_payload() -> None:
    store, _ = _store()
    attrs: dict[str, Any] = {}
    big = "x" * (MAX_INLINE_BYTES + 1)
    await maybe_offload(attrs, "prompt", big, store, "span-1")
    assert "prompt" not in attrs
    assert attrs["prompt_uri"].startswith("s3://helix-blobs/")


async def test_maybe_offload_inlines_when_store_is_none() -> None:
    attrs: dict[str, Any] = {}
    big = "x" * (MAX_INLINE_BYTES + 1)
    await maybe_offload(attrs, "completion", big, None, "span-1")
    assert attrs["completion"] == big
    assert "completion_uri" not in attrs


async def test_from_env_returns_none_without_endpoint(monkeypatch: Any) -> None:
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    assert BlobStore.from_env() is None


@pytest.mark.parametrize("missing", ["S3_ACCESS_KEY", "S3_SECRET_KEY"])
def test_from_env_requires_credentials_with_endpoint(monkeypatch: Any, missing: str) -> None:
    monkeypatch.setenv("S3_ENDPOINT", "http://localhost:9100")
    monkeypatch.setenv("S3_ACCESS_KEY", "a")
    monkeypatch.setenv("S3_SECRET_KEY", "b")
    monkeypatch.delenv(missing)
    with pytest.raises(ValueError, match="S3_ACCESS_KEY or S3_SECRET_KEY"):
        BlobStore.from_env()


def test_from_env_treats_empty_values_as_unset(monkeypatch: Any) -> None:
    env = {"S3_ENDPOINT": "http://localhost:9100", "S3_ACCESS_KEY": "a", "S3_SECRET_KEY": "b"}
    env |= dict.fromkeys(("S3_BUCKET_BLOBS", "S3_REGION", "S3_ADDRESSING_STYLE"), "")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    store = BlobStore.from_env()
    assert store is not None
    assert store._bucket == "helix-blobs"
    assert store._client.meta.region_name == "us-east-1"
