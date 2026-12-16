"""Promotion + canary eval for a fine-tuned embedding candidate.

After the trainer produces a checkpoint, this module runs the promotion loop:

1. **Index** — re-embeds the full corpus with the candidate model into a new
   Qdrant collection ``corpus.candidate.<job_id>`` without touching the live
   ``corpus.active`` alias.
2. **Before recall** — measures retrieval_recall@10 over the dev examples using
   the *current* ``corpus.active`` collection (baseline embedder).
3. **After recall** — measures retrieval_recall@10 using the candidate embedder
   against the new collection.
4. **Decision** — the paired gate (``GateConfig``) tests the per-question deltas at one
   level ``alpha``: at least ``min_n`` questions, the paired ``1 - alpha`` bootstrap CI's
   low end above ``min_effect``, and more improved than regressed questions with an exact
   two-sided sign-test p below ``alpha``.  If all hold, the alias ``corpus.active`` is
   atomically swapped to the candidate collection (promoted); otherwise the collection is
   left in place and the job is archived (``metrics["reason"]`` says why).
   A candidate with no ``checkpoint_uri`` serving can load is never swapped in
   (archived, ``metrics["reason"] = "no_artifact_store"``).

Every candidate point carries ``checkpoint_uri`` (the collection manifest), written
at index time, before any swap; serving resolves the query embedder from it
(``helix.rag.embedder_resolver``).

Both heavy operations (indexing and retrieval) are injectable so tests run
without a model, a Qdrant instance, or gradient descent.  The default backends
build real ``Embedder`` instances lazily (model loading deferred to first call).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import statistics
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path
from typing import Any

from helix.eval.harness import Example
from helix.rag.promotion.stats import flip_counts, paired_bootstrap_ci, sign_test_p
from helix.runtime.sqlite_store import SqliteStore
from helix.tools.qdrant_adapter import Point, QdrantAdapter

# (corpus_path, collection_name) -> None — create + populate a Qdrant collection
IndexFn = Callable[[str, str], Awaitable[None]]

# (query_text, collection_name, top_k) -> list[doc_ids]
RetrieveFn = Callable[[str, str, int], Awaitable[list[str]]]

_POINT_NAMESPACE = uuid.UUID("a4f0c8d2-6b1e-4e3a-9c7d-0e1f2a3b4c5d")
ACTIVE_ALIAS = "corpus.active"
CANDIDATE_PREFIX = "corpus.candidate."

logger = logging.getLogger(__name__)


def _load_jsonl(path: str) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if stripped:
                docs.append(json.loads(stripped))
    return docs


@dataclass(frozen=True)
class GateConfig:
    """The promotion rule's parameters. ``alpha`` is the single test level for both the
    sign test and the paired CI (two-sided ``1 - alpha``), so the CI cannot veto a sign
    test that passes only because it is computed at a stricter level."""

    alpha: float = 0.10
    min_n: int = 30
    min_effect: float = 0.0

    def __post_init__(self) -> None:
        if not 0.0 < self.alpha < 1.0:
            raise ValueError(f"gate alpha must be in (0, 1), got {self.alpha}")
        if self.min_n < 1:
            raise ValueError(f"gate min_n must be >= 1, got {self.min_n}")
        # Recall deltas lie in [-1, 1]; this also rejects nan and inf.
        if not -1.0 < self.min_effect < 1.0:
            raise ValueError(f"gate min_effect must be in (-1, 1), got {self.min_effect}")

    @classmethod
    def from_env(cls) -> GateConfig:
        """Read ``HELIX_GATE_ALPHA``, ``HELIX_GATE_MIN_N``, ``HELIX_GATE_MIN_EFFECT``."""
        kwargs: dict[str, Any] = {}
        for name, cast in (("alpha", float), ("min_n", int), ("min_effect", float)):
            var = f"HELIX_GATE_{name.upper()}"
            raw = os.environ.get(var)
            if raw is not None:
                try:
                    kwargs[name] = cast(raw)
                except ValueError:
                    raise ValueError(f"{var}={raw!r} is not a valid {cast.__name__}") from None
        return cls(**kwargs)


DEFAULT_GATE_CONFIG = GateConfig()


@dataclass(frozen=True)
class PromoteConfig:
    """Hyper-parameters for the canary eval step."""

    vector_size: int = 768
    distance: str = "Cosine"
    top_k: int = 10
    bootstrap_samples: int = 10000  # matches scripts/analyze_canary_flips.py
    seed: int = 0
    gate: GateConfig = field(default_factory=GateConfig)


@dataclass
class PromoteResult:
    """Outcome of a promotion run."""

    job_id: str
    status: str  # "promoted" | "archived"
    collection: str  # candidate collection name (whether promoted or archived)
    metrics: dict[str, Any]  # before/after CIs, delta_mean, gate, paired, deltas[, reason]


def candidate_collection(job_id: str) -> str:
    """Canonical name for the candidate Qdrant collection."""
    return f"{CANDIDATE_PREFIX}{job_id}"


async def prune_candidates(adapter: QdrantAdapter, *, alias: str, keep: int = 3) -> list[str]:
    """Delete ``alias``'s candidate collections beyond the ``keep`` most recently indexed.

    Only candidates stamped with ``alias`` are considered, so a caller holding the
    per-alias promotion lock never races another alias's evaluation. Never deletes a
    collection that any alias points at (a promoted candidate is live). Collections
    without an ``indexed_at`` stamp (pre-stamp or still empty) are left alone, since
    their age is unknown. Returns the deleted names.
    """
    targets = await adapter.alias_targets()
    stamped: list[tuple[float, str]] = []
    for name in await adapter.collection_names():
        if not name.startswith(CANDIDATE_PREFIX) or name in targets:
            continue
        payload = await adapter.first_payload(name)
        if (
            payload
            and payload.get("alias") == alias
            and isinstance(payload.get("indexed_at"), int | float)
        ):
            stamped.append((float(payload["indexed_at"]), name))
    stamped.sort(reverse=True)
    doomed = [name for _, name in stamped[keep:]]
    for name in doomed:
        await adapter.delete_collection(name)
        logger.info("pruned archived candidate collection %s", name)
    return doomed


def _gold_doc_ids(example: Example) -> set[str]:
    facts = example.expected_output.get("supporting_facts", [])
    return {str(fact["doc_id"]) for fact in facts}


def _recall_at_k(retrieved: list[str], gold: set[str], k: int) -> float:
    if not gold:
        return 0.0
    return len(gold & set(retrieved[:k])) / len(gold)


def _bootstrap_ci(
    values: list[float],
    *,
    samples: int,
    seed: int,
    alpha: float = 0.05,
) -> dict[str, float]:
    n = len(values)
    if n == 0:
        return {"mean": 0.0, "std": 0.0, "ci_low": 0.0, "ci_high": 0.0, "n": 0}
    mean = statistics.fmean(values)
    std = statistics.pstdev(values)
    if n == 1:
        return {"mean": mean, "std": std, "ci_low": mean, "ci_high": mean, "n": n}
    rng = random.Random(seed)
    boot_means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(samples))
    ci_low = boot_means[int((alpha / 2) * samples)]
    ci_high = boot_means[min(int((1 - alpha / 2) * samples), samples - 1)]
    return {"mean": mean, "std": std, "ci_low": ci_low, "ci_high": ci_high, "n": n}


def paired_gate(
    before: list[float], after: list[float], config: PromoteConfig
) -> tuple[bool, dict[str, Any]]:
    """Decide on the paired per-question scores; returns (passed, gate/paired/deltas metrics)."""
    gate = config.gate
    deltas = [a - b for b, a in zip(before, after, strict=True)]
    ci = paired_bootstrap_ci(
        deltas, samples=config.bootstrap_samples, seed=config.seed, alpha=gate.alpha
    )
    flips = flip_counts(before, after)
    p = sign_test_p(flips["improved"], flips["regressed"])
    checks = {
        "min_n": len(deltas) >= gate.min_n,
        "ci_low_gt_min_effect": ci["ci_low"] > gate.min_effect,
        # Directional: a two-sided p < alpha from mostly *regressed* questions is no lift.
        "sign_test": flips["improved"] > flips["regressed"] and p < gate.alpha,
    }
    passed = all(checks.values())
    return passed, {
        "gate": {
            "rule": "n >= min_n and paired (1 - alpha) CI low > min_effect "
            "and improved > regressed with two-sided sign-test p < alpha",
            "alpha": gate.alpha,
            "min_n": gate.min_n,
            "min_effect": gate.min_effect,
            "checks": checks,
            "passed": passed,
        },
        "paired": {**ci, "sign_test_p": p, **flips},
        "deltas": deltas,
    }


def _make_default_index_fn(
    checkpoint_dir: str,
    adapter: QdrantAdapter,
    config: PromoteConfig,
    alias: str,
    checkpoint_uri: str | None,
) -> IndexFn:
    """Real backend: embed corpus with candidate model and upsert into collection."""
    manifest = {} if checkpoint_uri is None else {"checkpoint_uri": checkpoint_uri}

    async def _index(corpus_path: str, collection: str) -> None:
        from helix.rag.chunker import chunk_document
        from helix.tools.embedder import Embedder

        embedder = Embedder(model_name=checkpoint_dir)
        docs = _load_jsonl(corpus_path)

        await adapter.create_collection(
            collection, vector_size=config.vector_size, distance=config.distance
        )
        chunks = [
            chunk
            for doc in docs
            for chunk in chunk_document(str(doc["id"]), str(doc["text"]), str(doc["source"]))
        ]
        # Corpus embedding is minutes of CPU/GPU work: keep the event loop (heartbeats) free.
        vectors = (
            await asyncio.to_thread(embedder.embed_documents, [c.text for c in chunks])
            if chunks
            else []
        )
        indexed_at = time.time()
        points = [
            Point(
                id=str(uuid.uuid5(_POINT_NAMESPACE, c.chunk_id)),
                vector=v,
                payload={
                    "doc_id": c.doc_id,
                    "chunk_id": c.chunk_id,
                    "text": c.text,
                    "source": c.source,
                    # alias + indexed_at scope and order candidates for prune_candidates
                    "alias": alias,
                    "indexed_at": indexed_at,
                    **manifest,
                },
            )
            for c, v in zip(chunks, vectors, strict=True)
        ]
        if points:
            await adapter.upsert_to(collection, points)

    return _index


def _make_default_retrieve_fn(
    checkpoint_dir: str,
    adapter: QdrantAdapter,
    candidate: str,
) -> RetrieveFn:
    """Real backend: embed query with the appropriate model and search the collection."""
    from helix.tools.embedder import Embedder

    # Lazy-init: Embedder stores None for _encode until first call to embed_queries.
    baseline_embedder = Embedder()
    candidate_embedder = Embedder(model_name=checkpoint_dir)

    async def _retrieve(query: str, collection: str, k: int) -> list[str]:
        # Route on the candidate name, not ACTIVE_ALIAS, so any active_alias works.
        embedder = candidate_embedder if collection == candidate else baseline_embedder
        vec = embedder.embed_queries([query])[0]
        results = await adapter.search_in(collection, vec, top_k=k)
        return [str(r.payload.get("doc_id", "")) for r in results]

    return _retrieve


async def promote_candidate(
    checkpoint_dir: str | PathLike[str],
    corpus_path: str | PathLike[str],
    examples: list[Example],
    job_id: str,
    *,
    checkpoint_uri: str | None,
    adapter: QdrantAdapter,
    store: SqliteStore | None = None,
    config: PromoteConfig | None = None,
    index_fn: IndexFn | None = None,
    retrieve_fn: RetrieveFn | None = None,
    active_alias: str = ACTIVE_ALIAS,
) -> PromoteResult:
    """Index the candidate checkpoint, canary-eval on dev examples, and promote if better.

    Raises ``ValueError`` when ``examples`` is empty — there is nothing to measure.

    The ``active_alias`` (default ``corpus.active``) is swapped to the candidate collection
    only when the paired gate passes (``paired_gate``; a failure archives with
    ``reason="canary_too_small"`` or ``"not_significant"``) and ``checkpoint_uri`` is set:
    it is where serving loads the candidate's query embedder (an ``s3://`` artifact, or a
    local checkpoint dir in CLI mode). ``None`` (no artifact store) archives with
    ``reason="no_artifact_store"``, since no worker could embed queries for the candidate's
    vectors.  When a ``store`` is given (the CLI), its job record is updated to ``promoted``
    or ``archived`` with the full metrics regardless of outcome; the worker passes none and
    reports the result through ``CompleteTask``.
    """
    if not examples:
        raise ValueError("promote_candidate requires at least one example")

    cfg = config or PromoteConfig()
    ckpt = str(checkpoint_dir)
    corpus = str(corpus_path)
    coll = candidate_collection(job_id)

    _index = index_fn or _make_default_index_fn(ckpt, adapter, cfg, active_alias, checkpoint_uri)
    _retrieve = retrieve_fn or _make_default_retrieve_fn(ckpt, adapter, coll)

    if store is not None:
        await store.update_embedding_job(job_id, status="evaluating")

    # Step 1: index corpus with candidate model (does not touch corpus.active)
    await _index(corpus, coll)

    # Step 2: before recall — current corpus.active with baseline embedder
    before_scores: list[float] = []
    for ex in examples:
        gold = _gold_doc_ids(ex)
        retrieved = await _retrieve(str(ex.input.get("question", "")), active_alias, cfg.top_k)
        before_scores.append(_recall_at_k(retrieved, gold, cfg.top_k))

    # Step 3: after recall — candidate collection with candidate embedder
    after_scores: list[float] = []
    for ex in examples:
        gold = _gold_doc_ids(ex)
        retrieved = await _retrieve(str(ex.input.get("question", "")), coll, cfg.top_k)
        after_scores.append(_recall_at_k(retrieved, gold, cfg.top_k))

    before_ci = _bootstrap_ci(before_scores, samples=cfg.bootstrap_samples, seed=cfg.seed)
    after_ci = _bootstrap_ci(after_scores, samples=cfg.bootstrap_samples, seed=cfg.seed)
    delta = after_ci["mean"] - before_ci["mean"]

    passed, gate_metrics = paired_gate(before_scores, after_scores, cfg)
    promoted = passed and checkpoint_uri is not None
    status = "promoted" if promoted else "archived"

    if promoted:
        await adapter.set_alias(active_alias, coll)

    metrics: dict[str, Any] = {
        "before": before_ci,
        "after": after_ci,
        "delta_mean": round(delta, 6),
        **gate_metrics,
    }
    if not passed:
        metrics["reason"] = (
            "not_significant" if gate_metrics["gate"]["checks"]["min_n"] else "canary_too_small"
        )
    elif not promoted:
        metrics["reason"] = "no_artifact_store"
        logger.warning("job %s passed the gate but has no loadable checkpoint: archived", job_id)
    logger.info("job %s: %s (gate checks %s)", job_id, status, gate_metrics["gate"]["checks"])
    if store is not None:
        await store.update_embedding_job(
            job_id,
            status=status,
            metrics=metrics,
            artifact_uri=checkpoint_uri if promoted else None,
        )

    return PromoteResult(job_id=job_id, status=status, collection=coll, metrics=metrics)
