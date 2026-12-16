"""Serving follows the promoted embedder: the alias → (embedder, collection) resolver.

Qdrant is the real client in in-memory mode; models and S3 are stubs, so nothing is
downloaded. The end-to-end test promotes a candidate through the real promotion path
(default indexer, shared hybrid canary) and then serves ``deep_research`` from the alias.
"""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("qdrant_client")

from qdrant_client import AsyncQdrantClient  # noqa: E402

from helix.eval.harness import Example  # noqa: E402
from helix.logging import SpanLogger  # noqa: E402
from helix.rag.chunker import Chunk  # noqa: E402
from helix.rag.embedder_resolver import EmbedderResolver, ManifestError  # noqa: E402
from helix.rag.promotion.backends import build_promotion_backends  # noqa: E402
from helix.rag.promotion.promote import (  # noqa: E402
    PromoteConfig,
    candidate_collection,
    promote_candidate,
)
from helix.rag.retriever import HybridRetriever  # noqa: E402
from helix.tools.blob import BlobStore  # noqa: E402
from helix.tools.bm25 import BM25Index  # noqa: E402
from helix.tools.embedder import Embedder  # noqa: E402
from helix.tools.llm_cache import LLMCache  # noqa: E402
from helix.tools.qdrant_adapter import Point, QdrantAdapter  # noqa: E402
from helix.tools.reranker import Reranker  # noqa: E402
from helix.workflows.deep_research import (  # noqa: E402
    ResearchDeps,
    deep_research,
    using_research_deps,
)

_JOB = "00000000-0000-4000-8000-0000000000c1"
_E1, _E2, _E3 = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]
# Base and candidate place the docs differently. The base query lands on "neg1" in the base
# space and on "neg2" in the candidate space; only the candidate query finds "gold" there.
_BASE = {"gold": _E1, "neg1": _E2, "neg2": _E3, "zeta": _E2}
_CAND = {"gold": _E3, "neg1": _E1, "neg2": _E2, "zeta": _E3}


def _space(table: dict[str, list[float]]) -> Any:
    def encode(texts: list[str], batch_size: int) -> list[list[float]]:
        # Texts arrive Nomic-prefixed ("search_query: zeta?"): key on the first word.
        return [table[t.split(": ", 1)[1].split()[0].strip("?")] for t in texts]

    return encode


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _resolver(
    adapter: QdrantAdapter, tmp_path: Path, *, blob_store: BlobStore | None = None, **kw: Any
) -> EmbedderResolver:
    def build(ckpt: str | None) -> Embedder:
        return Embedder(ckpt or "base", encode_fn=_space(_CAND if ckpt else _BASE))

    return EmbedderResolver(
        adapter, build, models_dir=tmp_path / "models", blob_store=blob_store, **kw
    )


async def _collection(
    adapter: QdrantAdapter, name: str, payload: dict[str, Any] | None = None
) -> None:
    await adapter.create_collection(name, vector_size=3)
    await adapter.upsert_to(
        name, [Point(id=1, vector=_E1, payload={"doc_id": "d", **(payload or {})})]
    )


def _adapter() -> QdrantAdapter:
    return QdrantAdapter(client=AsyncQdrantClient(location=":memory:"))


async def test_a_base_collection_without_a_manifest_serves_the_base_embedder(
    tmp_path: Path,
) -> None:
    async with _adapter() as adapter:
        await _collection(adapter, "corpus.base")
        await adapter.set_alias("corpus.active", "corpus.base")
        embedder, collection = await _resolver(adapter, tmp_path).resolve()
    assert (embedder.model_name, collection) == ("base", "corpus.base")


async def test_a_candidate_without_a_manifest_fails_closed(tmp_path: Path) -> None:
    """A candidate promoted before manifests existed: refuse, never serve base vectors."""
    async with _adapter() as adapter:
        await _collection(adapter, candidate_collection(_JOB))
        await adapter.set_alias("corpus.active", candidate_collection(_JOB))
        with pytest.raises(ManifestError, match="no checkpoint manifest.*base collection"):
            await _resolver(adapter, tmp_path).resolve()


class _FakeS3:
    def __init__(self, objects: dict[tuple[str, str], bytes]) -> None:
        self.objects = objects
        self.downloads = 0

    def download_file(self, bucket: str, key: str, path: str) -> None:
        self.downloads += 1
        Path(path).write_bytes(self.objects[(bucket, key)])


def _checkpoint_tarball(job_id: str) -> bytes:
    """The shape ``_tar_dir`` uploads: one top-level dir named after the job."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"weights"
        info = tarfile.TarInfo(f"{job_id}/model.safetensors")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def test_an_s3_checkpoint_is_downloaded_once_and_served(tmp_path: Path) -> None:
    uri = f"s3://helix-blobs/artifacts/{_JOB}.tar.gz"
    s3 = _FakeS3({("helix-blobs", f"artifacts/{_JOB}.tar.gz"): _checkpoint_tarball(_JOB)})
    blobs = BlobStore(s3, bucket="helix-blobs")
    async with _adapter() as adapter:
        await _collection(adapter, candidate_collection(_JOB), {"checkpoint_uri": uri})
        await adapter.set_alias("corpus.active", candidate_collection(_JOB))
        embedder, _ = await _resolver(adapter, tmp_path, blob_store=blobs).resolve()
        # A restarted worker reuses the extracted checkpoint.
        again, _ = await _resolver(adapter, tmp_path, blob_store=blobs).resolve()

    model_dir = tmp_path / "models" / "serving" / _JOB
    assert embedder.model_name == again.model_name == str(model_dir)
    assert (model_dir / "model.safetensors").read_bytes() == b"weights"
    assert s3.downloads == 1
    assert [p.name for p in model_dir.parent.iterdir()] == [_JOB]  # no staging left behind


@pytest.mark.parametrize(
    "uri",
    [
        f"s3://other-bucket/artifacts/{_JOB}.tar.gz",
        "s3://helix-blobs/2026/01/01/span.bin",
        "s3://helix-blobs/artifacts/../x.tar.gz",
        "relative/ckpt",  # would be read as a Hugging Face hub id
        "/no/such/checkpoint",
    ],
)
async def test_an_untrusted_checkpoint_uri_is_refused(uri: str, tmp_path: Path) -> None:
    blobs = BlobStore(_FakeS3({}), bucket="helix-blobs")
    async with _adapter() as adapter:
        await _collection(adapter, candidate_collection(_JOB), {"checkpoint_uri": uri})
        await adapter.set_alias("corpus.active", candidate_collection(_JOB))
        with pytest.raises(ManifestError):
            await _resolver(adapter, tmp_path, blob_store=blobs).resolve()


async def test_an_s3_checkpoint_without_an_artifact_store_is_refused(tmp_path: Path) -> None:
    async with _adapter() as adapter:
        uri = f"s3://helix-blobs/artifacts/{_JOB}.tar.gz"
        await _collection(adapter, candidate_collection(_JOB), {"checkpoint_uri": uri})
        await adapter.set_alias("corpus.active", candidate_collection(_JOB))
        with pytest.raises(ManifestError, match="S3_ENDPOINT is unset"):
            await _resolver(adapter, tmp_path).resolve()


# --- End to end: promote, serve, roll back ------------------------------------------

_DOCS = [{"id": d, "text": d, "source": "s"} for d in ("gold", "neg1", "neg2")]
_EXAMPLES = [
    Example(
        id="ex1",
        input={"question": "zeta?"},
        expected_output={"supporting_facts": [{"doc_id": "gold"}]},
    )
]


class _FakeLLM:
    async def __call__(self, **kwargs: Any) -> SimpleNamespace:
        system = kwargs["messages"][0]["content"]
        # Decompose to the question itself, so serving issues the canary's exact query.
        content = json.dumps(["zeta?"]) if "decompose" in system.lower() else "x\nCITATIONS: "
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )


async def test_serving_follows_promotion_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import helix.rag.chunker as chunker
    import helix.tools.embedder as embedder_mod

    ckpt = tmp_path / "ckpt"
    ckpt.mkdir()
    # The promotion's default indexer builds Embedder(model_name=<ckpt>) and chunks the corpus.
    monkeypatch.setattr(
        embedder_mod,
        "Embedder",
        lambda model_name, **_: Embedder(model_name, encode_fn=_space(_CAND)),
    )
    monkeypatch.setattr(
        chunker, "chunk_document", lambda d, text, s: [Chunk(f"{d}#0", d, text, s, 1)]
    )
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text("\n".join(json.dumps(d) for d in _DOCS), encoding="utf-8")
    bm25 = tmp_path / "bm25.pkl"
    BM25Index.build([]).save(bm25)  # dense-only ranking, so the query embedder decides
    keep_order = Reranker(predict_fn=lambda pairs: [-float(i) for i in range(len(pairs))])
    spans = SpanLogger(tmp_path / "spans.jsonl")
    clock = _Clock()

    async with _adapter() as adapter:
        await adapter.create_collection("corpus.base", vector_size=3)
        await adapter.upsert_to(
            "corpus.base",
            [
                Point(
                    id=i,
                    vector=_BASE[d["id"]],
                    payload={"doc_id": d["id"], "chunk_id": f"{d['id']}#0"},
                )
                for i, d in enumerate(_DOCS)
            ],
        )
        await adapter.set_alias("corpus.active", "corpus.base")

        serving = _resolver(adapter, tmp_path, clock=clock)
        deps = ResearchDeps(
            retriever=HybridRetriever(serving, adapter, BM25Index.load(bm25), keep_order),
            top_k=1,
            span_logger=spans,
            cache=LLMCache(tmp_path / "llm_cache"),
            completion_fn=_FakeLLM(),
            cost_fn=lambda _raw: 0.0,
        )

        async def serve() -> list[str]:
            with using_research_deps(deps):
                answer = await deep_research.local(question="zeta?")
            retrieved = answer.metadata["retrieved_doc_ids"]
            assert isinstance(retrieved, list)
            return retrieved

        assert await serve() == ["neg1"]  # base pair

        _, retrieve_fn = build_promotion_backends(
            base_embedder=_resolver(adapter, tmp_path, ttl_s=0),
            candidate_embedder=Embedder(str(ckpt), encode_fn=_space(_CAND)),
            reranker=keep_order,
            adapter=adapter,
            candidate_collection=candidate_collection(_JOB),
            bm25_path=str(bm25),
            span_logger=spans,
        )
        result = await promote_candidate(
            ckpt,
            corpus,
            _EXAMPLES,
            _JOB,
            checkpoint_uri=str(ckpt),
            adapter=adapter,
            config=PromoteConfig(vector_size=3, top_k=1),
            retrieve_fn=retrieve_fn,
        )
        assert result.status == "promoted"
        assert result.metrics["before"]["mean"] == 0.0
        assert result.metrics["after"]["mean"] == 1.0

        # Within the TTL the cached pair holds, and it searches its own collection: the base
        # query against the now-aliased candidate vectors would have returned "neg2".
        assert await serve() == ["neg1"]

        clock.now += 61  # TTL elapsed: the candidate embedder serves, with canary recall
        assert await serve() == ["gold"]
        assert serving.model_name == str(ckpt)

        await adapter.set_alias("corpus.active", "corpus.base")  # roll back
        clock.now += 61
        assert await serve() == ["neg1"]
        assert serving.model_name == "base"
