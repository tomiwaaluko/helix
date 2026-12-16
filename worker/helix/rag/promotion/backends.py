"""Promotion canary backends shared by the CLI (``helix finetune``) and the worker.

One source of truth: the research path and the production finetune worker must
decide promotion on the same retrieval pipeline, or a CLI result says nothing
about what the worker will promote (see ISSUES.md "Promotion canary decided on
dense-only recall").
"""

from __future__ import annotations

from helix.logging import SpanLogger
from helix.rag.embedder_resolver import EmbedderResolver
from helix.rag.promotion.promote import IndexFn, RetrieveFn
from helix.rag.retriever import HybridRetriever
from helix.tools.bm25 import BM25Index
from helix.tools.embedder import Embedder
from helix.tools.qdrant_adapter import QdrantAdapter
from helix.tools.reranker import Reranker


def build_promotion_backends(
    *,
    base_embedder: Embedder | EmbedderResolver,
    candidate_embedder: Embedder,
    reranker: Reranker,
    adapter: QdrantAdapter,
    candidate_collection: str,
    bm25_path: str,
    span_logger: SpanLogger,
) -> tuple[IndexFn | None, RetrieveFn]:
    """Return (index_fn, retrieve_fn) for the promotion canary.

    The canary runs the *full hybrid pipeline* (dense + BM25 + rerank) so the
    promotion decision reflects end-to-end retrieval, not dense recall in
    isolation: a candidate that improves dense recall but is washed out by the
    reranker should not be promoted. Both arms share the BM25 index and reranker
    (model-independent); only the dense embedder and its target collection differ:

    * any non-candidate collection → ``base_embedder`` over ``adapter``'s alias (the
      live alias being evaluated). Pass the serving ``EmbedderResolver`` so the "before"
      arm is what serving gets, including after an earlier promotion.
    * candidate collection → the fine-tuned checkpoint over its fresh collection.

    Returns ``None`` for ``index_fn`` so promotion re-embeds the corpus with the
    candidate model via its default indexer; only retrieval is overridden here.
    """
    bm25 = BM25Index.load(bm25_path)
    base_retriever = HybridRetriever(
        base_embedder, adapter, bm25, reranker, span_logger=span_logger
    )
    candidate_retriever = HybridRetriever(
        candidate_embedder,
        adapter.for_collection(candidate_collection),
        bm25,
        reranker,
        span_logger=span_logger,
    )

    async def _retrieve(query: str, collection: str, k: int) -> list[str]:
        retriever = candidate_retriever if collection == candidate_collection else base_retriever
        docs = await retriever.retrieve(query, top_k=k)
        # Doc-level, order-preserving dedup — matches how the workflow builds
        # Answer.metadata["retrieved_doc_ids"], so recall is measured identically.
        return list(dict.fromkeys(doc.id for doc in docs))

    return None, _retrieve
