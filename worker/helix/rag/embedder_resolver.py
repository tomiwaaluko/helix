"""Resolve a Qdrant alias to its concrete collection and the query embedder that built it.

A promotion repoints the alias at ``corpus.candidate.<checkpoint_id>``, whose vectors only the
fine-tuned checkpoint can match. Every point the promotion indexes carries the
checkpoint's location as ``checkpoint_uri`` (the collection manifest), so serving reads
the alias target, then that manifest, and embeds queries with the matching model:

* manifest ``checkpoint_uri`` ``s3://<bucket>/artifacts/<checkpoint_id>.tar.gz`` → downloaded
  and extracted once into ``<models_dir>/serving/<checkpoint_id>``. Current workers use
  ``<job_id>.<execution_id>`` and older manifests use the job ID alone;
* manifest ``checkpoint_uri`` that is a directory under ``models_dir`` → loaded in place
  (local CLI promotions; nothing outside ``models_dir`` is loaded with remote code);
* no manifest on a base collection → the base embedder;
* no manifest on a candidate collection → :class:`ManifestError`. Never guess: a base
  query vector against candidate vectors degrades recall silently.

The (embedder, collection) pair is resolved together and the caller searches the
concrete collection, so an alias swap between the embed and search steps cannot
pair a query vector with the wrong vector space.

A failed load of a new target raises by default: a measurement (a promotion canary,
an eval) must evaluate the current alias target or nothing. Only long-lived serving
passes ``keep_serving=True``: the current pair keeps answering and the load is retried
after ``retry_s``; with no current pair the error is still raised (fail closed).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tarfile
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from helix.rag.promotion.promote import CANDIDATE_PREFIX
from helix.runtime.threads import to_thread_to_completion
from helix.tools.blob import BlobStore
from helix.tools.embedder import Embedder
from helix.tools.qdrant_adapter import QdrantAdapter

# checkpoint dir, or None for the base model -> an Embedder (model loaded lazily)
BuildEmbedder = Callable[[str | None], Embedder]

logger = logging.getLogger(__name__)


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
        retry_s: float = 5.0,
        keep_serving: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter
        self._build = build
        self._models_dir = models_dir
        self._blobs = blob_store
        self._ttl = ttl_s
        self._retry = min(retry_s, ttl_s)
        self._keep_serving = keep_serving
        self._clock = clock
        self._lock = asyncio.Lock()
        self._current: tuple[Embedder, str] | None = None
        self._expires = 0.0

    @property
    def model_name(self) -> str:
        """The model behind the last resolution (named in eval reports)."""
        return self._current[0].model_name if self._current else "unresolved"

    async def resolve(self, *, refresh: bool = False) -> tuple[Embedder, str]:
        """Return the query embedder and the concrete collection it must search.

        ``refresh`` re-reads the alias now, ignoring the TTL (after a failed search).
        """
        async with self._lock:
            if refresh or self._current is None or self._clock() >= self._expires:
                alias = self._adapter.alias
                collection = await self._adapter.alias_target(alias) or alias
                if self._current is None or self._current[1] != collection:
                    try:
                        loaded = await self._load(collection)
                    except Exception:
                        if not self._keep_serving or self._current is None:
                            raise
                        logger.exception(
                            "query embedder for %s failed to load; still serving %s",
                            collection,
                            self._current[1],
                        )
                        self._expires = self._clock() + self._retry
                        return self._current
                    # Keep only the live pair: a superseded model is freed once in-flight
                    # queries holding it finish.
                    self._current = (loaded, collection)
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
        await to_thread_to_completion(embedder.load)
        return embedder

    async def _checkpoint_dir(self, uri: str) -> str:
        if not uri.startswith("s3://"):
            # A relative or missing path would be read as a Hugging Face hub id, and a
            # directory elsewhere is not ours to load with remote code.
            if not await asyncio.to_thread(_is_local_checkpoint, Path(uri), self._models_dir):
                raise ManifestError(
                    f"checkpoint {uri!r} is not an existing directory under {self._models_dir}"
                )
            return uri
        # Read the S3 settings only when a manifest needs them.
        blobs = self._blobs or BlobStore.from_env()
        if blobs is None:
            raise ManifestError(f"checkpoint {uri!r} is in S3 but S3_ENDPOINT is unset")
        try:
            checkpoint_id = blobs.artifact_checkpoint_id(uri)
        except ValueError as exc:
            raise ManifestError(str(exc)) from exc
        # shortcut: extracted checkpoints are never deleted; prune them if promotions get frequent.
        target = self._models_dir / "serving" / checkpoint_id
        if not target.is_dir():
            target.parent.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=".checkpoint-"))
            try:
                tarball = staging / "artifact.tar.gz"
                await blobs.download_artifact(uri, tarball)
                await asyncio.to_thread(_extract, tarball, staging)
                # The tarball's top-level directory matches the artifact filename stem.
                if not target.is_dir():
                    os.replace(staging / checkpoint_id, target)
            finally:
                await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
        return str(target)


def _is_local_checkpoint(path: Path, models_dir: Path) -> bool:
    return (
        path.is_absolute() and path.resolve().is_relative_to(models_dir.resolve()) and path.is_dir()
    )


def _extract(tarball: Path, dest: Path) -> None:
    with tarfile.open(tarball, mode="r:gz") as tar:
        tar.extractall(dest, filter="data")
