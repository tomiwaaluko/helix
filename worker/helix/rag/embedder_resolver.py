"""Resolve a Qdrant alias to its concrete collection and the query embedder that built it.

A promotion repoints the alias at ``corpus.candidate.<job_id>``, whose vectors only the
fine-tuned checkpoint can match. Every point the promotion indexes carries the
checkpoint's location as ``checkpoint_uri`` (the collection manifest), so serving reads
the alias target, then that manifest, and embeds queries with the matching model:

* manifest ``checkpoint_uri`` ``s3://<bucket>/artifacts/<job_id>.tar.gz`` → downloaded and
  extracted once into ``<models_dir>/serving/<job_id>``;
* manifest ``checkpoint_uri`` that is an absolute directory → loaded in place (local CLI);
* no manifest on a base collection → the base embedder;
* no manifest on a candidate collection → :class:`ManifestError`. Never guess: a base
  query vector against candidate vectors degrades recall silently.

The (embedder, collection) pair is resolved together and the caller searches the
concrete collection, so an alias swap between the embed and search steps cannot
pair a query vector with the wrong vector space.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tarfile
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from helix.rag.promotion.promote import CANDIDATE_PREFIX
from helix.tools.blob import BlobStore
from helix.tools.embedder import Embedder
from helix.tools.qdrant_adapter import QdrantAdapter

# checkpoint dir, or None for the base model -> an Embedder (model loaded lazily)
BuildEmbedder = Callable[[str | None], Embedder]


class ManifestError(RuntimeError):
    """The alias target's query embedder cannot be determined or loaded."""


class EmbedderResolver:
    """Cached alias → (embedder, concrete collection) resolution for one alias."""

    def __init__(
        self,
        adapter: QdrantAdapter,
        build: BuildEmbedder,
        *,
        models_dir: Path,
        blob_store: BlobStore | None = None,
        ttl_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter
        self._build = build
        self._models_dir = models_dir
        self._blobs = blob_store
        self._ttl = ttl_s
        self._clock = clock
        self._lock = asyncio.Lock()
        self._current: tuple[Embedder, str] | None = None
        self._expires = 0.0

    @property
    def model_name(self) -> str:
        """The model behind the last resolution (named in eval reports)."""
        return self._current[0].model_name if self._current else "unresolved"

    async def resolve(self) -> tuple[Embedder, str]:
        """Return the query embedder and the concrete collection it must search."""
        async with self._lock:
            if self._current is None or self._clock() >= self._expires:
                alias = self._adapter.alias
                collection = await self._adapter.alias_target(alias) or alias
                if self._current is None or self._current[1] != collection:
                    # Keep only the live pair: a superseded model is freed once in-flight
                    # queries holding it finish.
                    self._current = (await self._load(collection), collection)
                self._expires = self._clock() + self._ttl
            return self._current

    async def _load(self, collection: str) -> Embedder:
        payload = await self._adapter.first_payload(collection) or {}
        uri = payload.get("checkpoint_uri")
        if uri is None:
            if collection.startswith(CANDIDATE_PREFIX):
                raise ManifestError(
                    f"{collection} (target of alias {self._adapter.alias!r}) is a promoted "
                    "candidate with no checkpoint manifest, so no query embedder matches its "
                    "vectors; point the alias back at the base collection (see ISSUES.md)"
                )
            embedder = self._build(None)
        else:
            embedder = self._build(await self._checkpoint_dir(str(uri)))
        # Cold loads take tens of seconds: keep the event loop (heartbeats) free.
        await asyncio.to_thread(embedder.load)
        return embedder

    async def _checkpoint_dir(self, uri: str) -> str:
        if not uri.startswith("s3://"):
            # A relative or missing path would be read as a Hugging Face hub id.
            if not (os.path.isabs(uri) and await asyncio.to_thread(os.path.isdir, uri)):
                raise ManifestError(f"checkpoint {uri!r} is not an existing absolute directory")
            return uri
        if self._blobs is None:
            raise ManifestError(f"checkpoint {uri!r} is in S3 but S3_ENDPOINT is unset")
        try:
            job_id = self._blobs.artifact_job_id(uri)
        except ValueError as exc:
            raise ManifestError(str(exc)) from exc
        # shortcut: extracted checkpoints are never deleted; prune them if promotions get frequent.
        target = self._models_dir / "serving" / job_id
        if not target.is_dir():
            target.parent.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{job_id}."))
            try:
                tarball = staging / "artifact.tar.gz"
                await self._blobs.download_artifact(uri, tarball)
                await asyncio.to_thread(_extract, tarball, staging)
                # The tarball's single top-level dir is the job id (_tar_dir's arcname).
                if not target.is_dir():
                    os.replace(staging / job_id, target)
            finally:
                await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
        return str(target)


def _extract(tarball: Path, dest: Path) -> None:
    with tarfile.open(tarball, mode="r:gz") as tar:
        tar.extractall(dest, filter="data")
