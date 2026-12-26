"""Serving follows the promoted embedder: the alias → (embedder, collection) resolver.

Qdrant is the real client in in-memory mode; models and S3 are stubs, so nothing is
downloaded. The end-to-end test promotes a candidate through the real promotion path
(default indexer, shared hybrid canary) and then serves ``deep_research`` from the alias.
"""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
import time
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
    def __init__(
        self, objects: dict[tuple[str, str], bytes], *, fail: int = 0, delay_s: float = 0.0
    ) -> None:
        self.objects = objects
        self.downloads = 0
        self.fail = fail  # the first `fail` downloads raise
        self.delay_s = delay_s

    def download_file(self, bucket: str, key: str, path: str) -> None:
        self.downloads += 1
        time.sleep(self.delay_s)
        if self.downloads <= self.fail:
            raise ConnectionError("minio unreachable")
        Path(path).write_bytes(self.objects[(bucket, key)])


def _checkpoint_tarball(
    checkpoint_id: str, *, extra: str | None = None, weights: bytes = b"weights"
) -> bytes:
    """The shape ``_tar_dir`` uploads: one top-level dir named after the checkpoint."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in [extra, f"{checkpoint_id}/model.safetensors"]:
            if name is not None:
                info = tarfile.TarInfo(name)
                info.size = len(weights)
                tar.addfile(info, io.BytesIO(weights))
    return buf.getvalue()


async def _alias_s3_candidate(adapter: QdrantAdapter) -> None:
    uri = f"s3://helix-blobs/artifacts/{_JOB}.tar.gz"
    await _collection(adapter, candidate_collection(_JOB), {"checkpoint_uri": uri})
    await adapter.set_alias("corpus.active", candidate_collection(_JOB))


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


async def test_serving_uses_the_exact_checkpoint_for_two_attempts_of_one_job(
    tmp_path: Path,
) -> None:
    artifacts = [_JOB, f"{_JOB}.{'a' * 32}", f"{_JOB}.{'b' * 32}"]
    keys = [f"artifacts/{name}.tar.gz" for name in artifacts]
    s3 = _FakeS3(
        {
            ("helix-blobs", key): _checkpoint_tarball(name, weights=name.encode())
            for key, name in zip(keys, artifacts, strict=True)
        }
    )
    async with _adapter() as adapter:
        resolver = _resolver(adapter, tmp_path, blob_store=BlobStore(s3))
        for key, name in zip(keys, artifacts, strict=True):
            collection = candidate_collection(name)
            await _collection(adapter, collection, {"checkpoint_uri": f"s3://helix-blobs/{key}"})
            await adapter.set_alias("corpus.active", collection)
            embedder, target = await resolver.resolve(refresh=True)
            model_dir = tmp_path / "models" / "serving" / name
            assert (embedder.model_name, target) == (str(model_dir), collection)
            assert (model_dir / "model.safetensors").read_bytes() == name.encode()
    assert s3.downloads == 3


@pytest.mark.parametrize(
    "uri",
    [
        f"s3://other-bucket/artifacts/{_JOB}.tar.gz",
        "s3://helix-blobs/2026/01/01/span.bin",
        "s3://helix-blobs/artifacts/../x.tar.gz",
        "relative/ckpt",  # would be read as a Hugging Face hub id
        "/no/such/checkpoint",
        "{tmp}",  # an existing directory, but outside models_dir
        "{tmp}/models/../elsewhere",
    ],
)
async def test_an_untrusted_checkpoint_uri_is_refused(uri: str, tmp_path: Path) -> None:
    uri = uri.format(tmp=tmp_path)
    (tmp_path / "elsewhere").mkdir()
    blobs = BlobStore(_FakeS3({}), bucket="helix-blobs")
    async with _adapter() as adapter:
        await _collection(adapter, candidate_collection(_JOB), {"checkpoint_uri": uri})
        await adapter.set_alias("corpus.active", candidate_collection(_JOB))
        with pytest.raises(ManifestError):
            await _resolver(adapter, tmp_path, blob_store=blobs).resolve()


@pytest.mark.parametrize("inherited_endpoint", [None, "http://127.0.0.1:1"])
async def test_an_s3_checkpoint_without_an_artifact_store_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited_endpoint: str | None
) -> None:
    # The resolver builds its own store from the environment, so a shell that exports
    # S3_ENDPOINT would make this test dial a real server. Pin the env either way.
    if inherited_endpoint:
        monkeypatch.setenv("S3_ENDPOINT", inherited_endpoint)
        monkeypatch.setenv("S3_ACCESS_KEY", "dummy")
        monkeypatch.setenv("S3_SECRET_KEY", "dummy")
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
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

    ckpt = tmp_path / "models" / "ckpt"
    ckpt.mkdir(parents=True)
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
            _EXAMPLES * 30,  # the default gate's min_n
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


# --- Availability: a swap must not take retrieval down ---------------------------------


async def test_serving_keeps_the_current_pair_when_a_load_fails_and_retries(
    tmp_path: Path,
) -> None:
    s3 = _FakeS3({("helix-blobs", f"artifacts/{_JOB}.tar.gz"): _checkpoint_tarball(_JOB)}, fail=1)
    clock = _Clock()
    async with _adapter() as adapter:
        await _collection(adapter, "corpus.base")
        await adapter.set_alias("corpus.active", "corpus.base")
        resolver = _resolver(
            adapter,
            tmp_path,
            blob_store=BlobStore(s3, bucket="helix-blobs"),
            clock=clock,
            keep_serving=True,
        )
        assert (await resolver.resolve())[1] == "corpus.base"

        await _alias_s3_candidate(adapter)
        clock.now += 61
        assert (await resolver.resolve())[1] == "corpus.base"  # download failed: keep serving
        assert (await resolver.resolve())[1] == "corpus.base"  # no retry storm
        assert s3.downloads == 1
        clock.now += 5  # the short retry deadline passed
        embedder, collection = await resolver.resolve()

    assert collection == candidate_collection(_JOB)
    assert embedder.model_name == str(tmp_path / "models" / "serving" / _JOB)
    assert s3.downloads == 2


async def test_a_canary_never_measures_a_superseded_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another promotion landed while this job waited; its checkpoint fails to load. The
    canary must fail, not measure "before" on the displaced model and swap over the
    real incumbent."""
    import helix.rag.chunker as chunker
    import helix.tools.embedder as embedder_mod

    ckpt = tmp_path / "models" / "ckpt"
    ckpt.mkdir(parents=True)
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
    BM25Index.build([]).save(bm25)
    s3 = _FakeS3({}, fail=99)
    incumbent = candidate_collection("00000000-0000-4000-8000-0000000000d4")

    async with _adapter() as adapter:
        await adapter.create_collection("corpus.base", vector_size=3)
        await adapter.upsert_to(
            "corpus.base",
            [
                Point(id=i, vector=_BASE[d["id"]], payload={"doc_id": d["id"], "chunk_id": d["id"]})
                for i, d in enumerate(_DOCS)
            ],
        )
        await adapter.set_alias("corpus.active", "corpus.base")
        canary_base = _resolver(
            adapter, tmp_path, blob_store=BlobStore(s3, bucket="helix-blobs"), ttl_s=0
        )
        await canary_base.resolve()  # warmed before the promotion lock, as the worker does

        uri = "s3://helix-blobs/artifacts/00000000-0000-4000-8000-0000000000d4.tar.gz"
        await _collection(adapter, incumbent, {"checkpoint_uri": uri})
        await adapter.set_alias("corpus.active", incumbent)

        _, retrieve_fn = build_promotion_backends(
            base_embedder=canary_base,
            candidate_embedder=Embedder(str(ckpt), encode_fn=_space(_CAND)),
            reranker=Reranker(predict_fn=lambda pairs: [-float(i) for i in range(len(pairs))]),
            adapter=adapter,
            candidate_collection=candidate_collection(_JOB),
            bm25_path=str(bm25),
            span_logger=SpanLogger(tmp_path / "spans.jsonl"),
        )
        with pytest.raises(ConnectionError):
            await promote_candidate(
                ckpt,
                corpus,
                _EXAMPLES,
                _JOB,
                checkpoint_uri=str(ckpt),
                adapter=adapter,
                config=PromoteConfig(vector_size=3, top_k=1),
                retrieve_fn=retrieve_fn,
            )
        assert await adapter.alias_target("corpus.active") == incumbent  # no swap


async def test_a_search_survives_its_cached_collection_being_pruned(tmp_path: Path) -> None:
    """A promotion prunes the displaced collection while other workers still cache it."""
    async with _adapter() as adapter:
        for name, doc in (("corpus.a", "old"), ("corpus.b", "new")):
            await adapter.create_collection(name, vector_size=3)
            await adapter.upsert_to(
                name, [Point(id=1, vector=_E2, payload={"doc_id": doc, "chunk_id": f"{doc}#0"})]
            )
        await adapter.set_alias("corpus.active", "corpus.a")
        retriever = HybridRetriever(
            _resolver(adapter, tmp_path, clock=_Clock()),
            adapter,
            BM25Index.build([]),
            Reranker(predict_fn=lambda pairs: [0.0] * len(pairs)),
        )
        assert [d.id for d in await retriever.retrieve("zeta?")] == ["old"]

        await adapter.set_alias("corpus.active", "corpus.b")
        await adapter.delete_collection("corpus.a")  # pruned, well within the TTL
        assert [d.id for d in await retriever.retrieve("zeta?")] == ["new"]


async def test_concurrent_first_resolves_download_once(tmp_path: Path) -> None:
    s3 = _FakeS3(
        {("helix-blobs", f"artifacts/{_JOB}.tar.gz"): _checkpoint_tarball(_JOB)}, delay_s=0.05
    )
    async with _adapter() as adapter:
        await _alias_s3_candidate(adapter)
        resolver = _resolver(adapter, tmp_path, blob_store=BlobStore(s3, bucket="helix-blobs"))
        pairs = await asyncio.gather(*(resolver.resolve() for _ in range(8)))

    assert s3.downloads == 1
    assert len({id(embedder) for embedder, _ in pairs}) == 1


async def test_a_hostile_checkpoint_archive_cannot_write_outside_its_staging_dir(
    tmp_path: Path,
) -> None:
    # Staging is models/serving/.<job>.*/, so this member would land at models/escaped.txt.
    tarball = _checkpoint_tarball(_JOB, extra="../../escaped.txt")
    s3 = _FakeS3({("helix-blobs", f"artifacts/{_JOB}.tar.gz"): tarball})
    async with _adapter() as adapter:
        await _alias_s3_candidate(adapter)
        with pytest.raises(tarfile.TarError):
            await _resolver(
                adapter, tmp_path, blob_store=BlobStore(s3, bucket="helix-blobs")
            ).resolve()

    assert not (tmp_path / "models" / "escaped.txt").exists()
    assert not (tmp_path / "models" / "serving" / _JOB).exists()


# --- Wiring: every production query path and canary arm uses the resolver ------------


def _stub_base(monkeypatch: pytest.MonkeyPatch) -> None:
    import helix.cli as cli_mod

    monkeypatch.setattr(
        cli_mod, "_build_embedder", lambda span_logger: Embedder("base", encode_fn=_space(_BASE))
    )


async def test_worker_and_cli_serving_use_the_resolver(tmp_path: Path) -> None:
    import helix.cli as cli_mod
    from helix.worker.__main__ import _build_deps

    bm25 = tmp_path / "bm25.pkl"
    BM25Index.build([]).save(bm25)
    deps = _build_deps(
        qdrant_url="http://unused",
        qdrant_path=str(tmp_path / "q1"),
        bm25_path=bm25,
        collection_alias="corpus.active",
        top_k=10,
        model=None,
        span_logger=SpanLogger(tmp_path / "s.jsonl"),
        models_dir=tmp_path / "models",
    )
    adapter, retriever = await cli_mod._open_retriever(
        qdrant_url="http://unused",
        qdrant_path=str(tmp_path / "q2"),
        bm25_path=str(bm25),
        span_logger=SpanLogger(tmp_path / "s.jsonl"),
    )
    async with deps.retriever._adapter, adapter:
        worker, cli = deps.retriever._embedder, retriever._embedder
        assert isinstance(worker, EmbedderResolver) and isinstance(cli, EmbedderResolver)
        # Only the long-lived worker falls back to its current pair; CLI runs are measurements.
        assert worker._keep_serving and not cli._keep_serving


async def test_the_cli_reads_s3_settings_only_for_an_s3_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import helix.cli as cli_mod

    _stub_base(monkeypatch)
    monkeypatch.setenv("S3_ENDPOINT", "http://minio.invalid")
    monkeypatch.delenv("S3_ACCESS_KEY", raising=False)
    async with _adapter() as adapter:
        await _collection(adapter, "corpus.base")
        await adapter.set_alias("corpus.active", "corpus.base")
        resolver = cli_mod._build_resolver(
            adapter, SpanLogger(tmp_path / "s.jsonl"), models_dir=tmp_path / "models"
        )
        assert (await resolver.resolve())[1] == "corpus.base"
