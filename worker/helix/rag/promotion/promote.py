"""Promotion + canary eval for a fine-tuned embedding candidate.

After the trainer produces a checkpoint, this module runs the promotion loop:

1. **Index** — re-embeds the full corpus with the candidate model into a new
   Qdrant collection ``corpus.candidate.<checkpoint_id>`` without touching the live
   ``corpus.active`` alias.
2. **Before recall** — measures retrieval_recall@10 over the dev examples using
   the *current* ``corpus.active`` collection (baseline embedder).
3. **After recall** — measures retrieval_recall@10 using the candidate embedder
   against the new collection.
4. **Decision** — the paired gate (``GateConfig``) tests the per-question deltas at one
   level ``alpha``: at least ``min_n`` questions, the paired ``1 - alpha`` bootstrap CI's
   low end above ``min_effect``, and more improved than regressed questions with an exact
   two-sided sign-test p below ``alpha``, and, when a regression budget is set, no more
   Hit->Miss questions than it allows (each labelled with its ``classify()`` failure
   signature, overall and per signature).  If all hold, the alias ``corpus.active`` is
   atomically swapped to the candidate collection (promoted); otherwise the collection is
   left in place and the job is archived (``metrics["reason"]`` says why).
   A candidate with no ``checkpoint_uri`` serving can load is never swapped in
   (archived, ``metrics["reason"] = "no_artifact_store"``).
   The gate also records how many candidates this canary has judged (``canary_uses``) and the
   canary file's sha256; past ``max_canary_uses`` it logs a warning and sets
   ``canary_reuse_exceeded``, but never changes the decision.

Every candidate point carries ``checkpoint_uri`` (the collection manifest), written
at index time, before any swap; serving resolves the query embedder from it
(``helix.rag.embedder_resolver``).

Both heavy operations (indexing and retrieval) are injectable so tests run
without a model, a Qdrant instance, or gradient descent.  The default backends
build real ``Embedder`` instances lazily (model loading deferred to first call).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import statistics
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from os import PathLike
from pathlib import Path
from typing import Any

from helix.eval.corpus import load_corpus
from helix.eval.harness import Example
from helix.rag.miner.signatures import classify
from helix.rag.promotion.stats import (
    flip_counts,
    hit_to_miss_indices,
    paired_bootstrap_ci,
    sign_test_p,
)
from helix.runtime.sqlite_store import SqliteStore
from helix.runtime.threads import to_thread_to_completion
from helix.tools.qdrant_adapter import Point, QdrantAdapter

# (corpus_path, collection_name) -> None — create + populate a Qdrant collection
IndexFn = Callable[[str, str], Awaitable[None]]

# (query_text, collection_name, top_k) -> list[doc_ids]
RetrieveFn = Callable[[str, str, int], Awaitable[list[str]]]

# A Hit->Miss question retrieved no gold doc after, so classify() can only label it with these
# (multi_hop_miss needs a retrieved gold doc; ambiguous is unreachable): budgets accept only them.
BUDGET_SIGNATURES = ("lexical_only", "semantic_mismatch")
_BUDGET_ENV_PREFIX = "HELIX_GATE_MAX_HIT_TO_MISS_"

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
    test that passes only because it is computed at a stricter level.

    ``max_hit_to_miss`` caps the canary questions that go from a hit to a miss overall, and
    ``max_hit_to_miss_per_signature`` per ``classify()`` signature (``BUDGET_SIGNATURES``: the
    only labels a Hit->Miss question can get). Both are unset by default:
    the recorded borderline canaries have 3-4 Hit->Miss questions each and must promote.

    ``max_canary_uses`` is how many candidates one canary may judge before a pass is flagged as
    less trustworthy (each judged candidate leaks a little of the canary into the next choice).
    Past it the gate warns and records ``canary_reuse_exceeded``; it never archives on reuse."""

    alpha: float = 0.10
    min_n: int = 30
    min_effect: float = 0.0
    max_hit_to_miss: int | None = None
    max_hit_to_miss_per_signature: Mapping[str, int] = field(default_factory=dict)
    max_canary_uses: int = 5

    def __post_init__(self) -> None:
        if not 0.0 < self.alpha < 1.0:
            raise ValueError(f"gate alpha must be in (0, 1), got {self.alpha}")
        if self.min_n < 1:
            raise ValueError(f"gate min_n must be >= 1, got {self.min_n}")
        # Recall deltas lie in [-1, 1]; this also rejects nan and inf.
        if not -1.0 < self.min_effect < 1.0:
            raise ValueError(f"gate min_effect must be in (-1, 1), got {self.min_effect}")
        if self.max_hit_to_miss is not None and self.max_hit_to_miss < 0:
            raise ValueError(f"gate max_hit_to_miss must be >= 0, got {self.max_hit_to_miss}")
        if self.max_canary_uses < 1:
            raise ValueError(f"gate max_canary_uses must be >= 1, got {self.max_canary_uses}")
        for signature, cap in self.max_hit_to_miss_per_signature.items():
            if signature not in BUDGET_SIGNATURES or cap < 0:
                raise ValueError(
                    f"gate max_hit_to_miss_per_signature needs signatures from "
                    f"{BUDGET_SIGNATURES} (the only labels a Hit->Miss question can get) "
                    f"and caps >= 0, got {signature}={cap}"
                )

    @classmethod
    def from_env(cls) -> GateConfig:
        """Read ``HELIX_GATE_ALPHA``, ``HELIX_GATE_MIN_N``, ``HELIX_GATE_MIN_EFFECT``,
        ``HELIX_GATE_MAX_CANARY_USES``, ``HELIX_GATE_MAX_HIT_TO_MISS`` and
        ``HELIX_GATE_MAX_HIT_TO_MISS_<SIGNATURE>`` (``_LEXICAL_ONLY`` or ``_SEMANTIC_MISMATCH``).
        Any other ``_<SIGNATURE>`` raises, so a misspelt budget fails at startup instead of
        leaving the gate without one."""

        def read(name: str, cast: type[float] | type[int]) -> float | int | None:
            var = f"HELIX_GATE_{name.upper()}"
            raw = os.environ.get(var)
            if raw is None:
                return None
            try:
                return cast(raw)
            except ValueError:
                raise ValueError(f"{var}={raw!r} is not a valid {cast.__name__}") from None

        kwargs: dict[str, Any] = {}
        for name, cast in (
            ("alpha", float),
            ("min_n", int),
            ("min_effect", float),
            ("max_hit_to_miss", int),
            ("max_canary_uses", int),
        ):
            if (value := read(name, cast)) is not None:
                kwargs[name] = value
        per_signature: dict[str, Any] = {}
        for var in sorted(v for v in os.environ if v.startswith(_BUDGET_ENV_PREFIX)):
            signature = var.removeprefix(_BUDGET_ENV_PREFIX).lower()
            if signature not in BUDGET_SIGNATURES:
                raise ValueError(
                    f"{var} names no budget signature: a Hit->Miss question is labelled only "
                    f"{' or '.join(BUDGET_SIGNATURES)}"
                )
            per_signature[signature] = read(f"max_hit_to_miss_{signature}", int)
        return cls(**kwargs, max_hit_to_miss_per_signature=per_signature)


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


def file_sha256(path: str | PathLike[str]) -> str:
    """The canary file's sha256: tells whether two jobs on one split name judged the same file."""
    with Path(path).open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def candidate_collection(checkpoint_id: str) -> str:
    """Canonical name for the candidate Qdrant collection."""
    return f"{CANDIDATE_PREFIX}{checkpoint_id}"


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
    before: list[float],
    after: list[float],
    config: PromoteConfig,
    hit_to_miss: Sequence[Mapping[str, str]] = (),
) -> tuple[bool, dict[str, Any]]:
    """Decide on the paired per-question scores; returns (passed, gate/paired/deltas metrics).

    ``hit_to_miss`` holds the Hit->Miss questions as ``{"question_id", "signature"}``, in
    canary order. The overall budget counts flips from the scores; a per-signature budget
    needs every flip labelled.
    """
    gate = config.gate
    deltas = [a - b for b, a in zip(before, after, strict=True)]
    ci = paired_bootstrap_ci(
        deltas, samples=config.bootstrap_samples, seed=config.seed, alpha=gate.alpha
    )
    flips = flip_counts(before, after)
    if gate.max_hit_to_miss_per_signature and len(hit_to_miss) != flips["hit_to_miss"]:
        raise ValueError(
            f"a per-signature budget needs all {flips['hit_to_miss']} Hit->Miss questions "
            f"labelled, got {len(hit_to_miss)}"
        )
    by_signature = Counter(flip["signature"] for flip in hit_to_miss)
    p = sign_test_p(flips["improved"], flips["regressed"])
    checks = {
        "min_n": len(deltas) >= gate.min_n,
        "ci_low_gt_min_effect": ci["ci_low"] > gate.min_effect,
        # Directional: a two-sided p < alpha from mostly *regressed* questions is no lift.
        "sign_test": flips["improved"] > flips["regressed"] and p < gate.alpha,
        "regression_budget": (
            gate.max_hit_to_miss is None or flips["hit_to_miss"] <= gate.max_hit_to_miss
        )
        and all(by_signature[s] <= cap for s, cap in gate.max_hit_to_miss_per_signature.items()),
    }
    passed = all(checks.values())
    return passed, {
        "gate": {
            "rule": "n >= min_n and paired (1 - alpha) CI low > min_effect "
            "and improved > regressed with two-sided sign-test p < alpha "
            "and Hit->Miss questions within max_hit_to_miss (overall and per signature; "
            "unset means no budget)",
            "alpha": gate.alpha,
            "min_n": gate.min_n,
            "min_effect": gate.min_effect,
            "max_hit_to_miss": gate.max_hit_to_miss,
            "max_hit_to_miss_per_signature": dict(gate.max_hit_to_miss_per_signature),
            "hit_to_miss": [dict(flip) for flip in hit_to_miss],
            "checks": checks,
            "passed": passed,
        },
        "paired": {**ci, "sign_test_p": p, **flips},
        "deltas": deltas,
    }


def _label_hit_to_miss(
    examples: list[Example],
    flipped: list[int],
    after_retrieved: list[list[str]],
    corpus_path: str,
) -> list[dict[str, str]]:
    """Label each Hit->Miss question with the ``classify()`` signature of its after-arm miss."""
    corpus = load_corpus(
        corpus_path, {doc_id for i in flipped for doc_id in _gold_doc_ids(examples[i])}
    )
    labels: list[dict[str, str]] = []
    for i in flipped:
        ex, gold = examples[i], _gold_doc_ids(examples[i])
        signature = classify(
            query=str(ex.input.get("question", "")),
            # One label per question: overlap with any gold passage counts.
            gold_text=" ".join(corpus.get(doc_id, "") for doc_id in sorted(gold)),
            # Holds no gold doc here, so it cannot change the label; passed so the call stays
            # truthful if classify() starts using the ranking.
            retrieved_doc_ids=after_retrieved[i],
            all_gold_doc_ids=gold,
            missed_gold_doc_ids=gold,  # after-arm recall is 0: every gold doc was missed
        )
        labels.append({"question_id": ex.id, "signature": signature})
    return labels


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
            await to_thread_to_completion(embedder.embed_documents, [c.text for c in chunks])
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
    canary_uses: int | None = None,
    canary_sha256: str | None = None,
    before_promote: Callable[[], Awaitable[bool]] | None = None,
    collection: str | None = None,
) -> PromoteResult:
    """Index the candidate checkpoint, canary-eval on dev examples, and promote if better.

    Raises ``ValueError`` when ``examples`` is empty — there is nothing to measure.

    The ``active_alias`` (default ``corpus.active``) is swapped to the candidate collection
    only when the paired gate passes (``paired_gate``; a failure archives with
    ``reason="canary_too_small"``, ``"regression_budget"`` or ``"not_significant"``, in that
    order) and ``checkpoint_uri`` is set:
    it is where serving loads the candidate's query embedder (an ``s3://`` artifact, or a
    local checkpoint dir in CLI mode). ``None`` (no artifact store) archives with
    ``reason="no_artifact_store"``, since no worker could embed queries for the candidate's
    vectors.  When a ``store`` is given (the CLI), its job record is updated to ``promoted``
    or ``archived`` with the full metrics regardless of outcome; the worker passes none and
    reports the result through ``CompleteTask``.

    ``canary_uses`` (this job included; ``None`` when the caller cannot count) and
    ``canary_sha256`` are recorded in ``metrics["gate"]``. Over ``max_canary_uses`` logs a
    warning and sets ``canary_reuse_exceeded``; the decision is the same either way.
    """
    if not examples:
        raise ValueError("promote_candidate requires at least one example")

    cfg = config or PromoteConfig()
    ckpt = str(checkpoint_dir)
    corpus = str(corpus_path)
    coll = collection or candidate_collection(job_id)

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
    after_retrieved: list[list[str]] = []
    for ex in examples:
        gold = _gold_doc_ids(ex)
        retrieved = await _retrieve(str(ex.input.get("question", "")), coll, cfg.top_k)
        after_retrieved.append(retrieved[: cfg.top_k])
        after_scores.append(_recall_at_k(retrieved, gold, cfg.top_k))

    before_ci = _bootstrap_ci(before_scores, samples=cfg.bootstrap_samples, seed=cfg.seed)
    after_ci = _bootstrap_ci(after_scores, samples=cfg.bootstrap_samples, seed=cfg.seed)
    delta = after_ci["mean"] - before_ci["mean"]

    flipped = hit_to_miss_indices(before_scores, after_scores)
    hit_to_miss = (
        await asyncio.to_thread(_label_hit_to_miss, examples, flipped, after_retrieved, corpus)
        if flipped
        else []
    )
    passed, gate_metrics = paired_gate(before_scores, after_scores, cfg, hit_to_miss)
    # Recorded after the decision so reuse cannot change it: the operator curates new splits.
    reuse_exceeded = None if canary_uses is None else canary_uses > cfg.gate.max_canary_uses
    gate_metrics["gate"].update(
        canary_uses=canary_uses,
        max_canary_uses=cfg.gate.max_canary_uses,
        canary_reuse_exceeded=reuse_exceeded,
        canary_sha256=canary_sha256,
    )
    if reuse_exceeded:
        logger.warning(
            "job %s: canary (sha256 %s) has now judged %d candidates, over max_canary_uses=%d; "
            "a pass on it is less trustworthy, curate a new canary split",
            job_id,
            canary_sha256,
            canary_uses,
            cfg.gate.max_canary_uses,
        )
    promoted = passed and checkpoint_uri is not None
    aborted = False
    if promoted and before_promote is not None and not await before_promote():
        promoted = False
        aborted = True
    status = "promoted" if promoted else "archived"

    if promoted:
        await adapter.set_alias(active_alias, coll)

    metrics: dict[str, Any] = {
        "before": before_ci,
        "after": after_ci,
        "delta_mean": round(delta, 6),
        **gate_metrics,
    }
    if aborted:
        metrics["reason"] = "cancelled"
    elif not passed:
        checks = gate_metrics["gate"]["checks"]
        metrics["reason"] = (
            "canary_too_small"
            if not checks["min_n"]
            else "regression_budget"
            if not checks["regression_budget"]
            else "not_significant"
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
