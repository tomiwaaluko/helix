"""Unit tests for the promotion + canary-eval module.

All heavy operations (corpus indexing, Qdrant retrieval, model loading) are
stubbed so the tests run without Docker, the 0.5 GB model, or gradient descent.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from helix.eval.harness import Example
from helix.rag.promotion.promote import (
    GateConfig,
    PromoteConfig,
    PromoteResult,
    _bootstrap_ci,
    candidate_collection,
    file_sha256,
    promote_candidate,
)
from helix.rag.trainer.train import DEFAULT_BASE_MODEL, TrainConfig
from helix.runtime.sqlite_store import SqliteStore

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_GOLD_ID = "doc_gold"
_NEG_ID = "doc_neg"

_EXAMPLE = Example(
    id="ex_001",
    input={"question": "What is the capital of France?"},
    expected_output={
        "answer": "Paris",
        "supporting_facts": [{"doc_id": _GOLD_ID, "sent_id": 0}],
    },
)

# The smallest canary the default gate (min_n=30) will judge; each question flips Miss->Hit.
_CANARY = [_EXAMPLE] * 30

_EXAMPLE_NO_GOLD = Example(
    id="ex_002",
    input={"question": "Unknown?"},
    expected_output={"answer": "?", "supporting_facts": []},
)


@pytest.fixture
def corpus(tmp_path: Path) -> str:
    """A real corpus file: a Hit->Miss question is labelled from its gold passage's text."""
    path = tmp_path / "corpus.jsonl"
    path.write_text(json.dumps({"id": _GOLD_ID, "text": "Paris is the capital of France."}))
    return str(path)


class _StubAdapter:
    """Minimal QdrantAdapter stand-in that records alias swaps."""

    def __init__(self) -> None:
        self.aliases: dict[str, str] = {}

    async def set_alias(self, alias: str, collection: str) -> None:
        self.aliases[alias] = collection


def _make_index_fn(
    recorded: list[tuple[str, str]] | None = None,
) -> Any:
    async def _index(corpus_path: str, collection: str) -> None:
        if recorded is not None:
            recorded.append((corpus_path, collection))

    return _index


def _make_retrieve_fn(
    baseline_ids: list[str],
    candidate_ids: list[str],
    candidate_coll: str,
) -> Any:
    async def _retrieve(query: str, collection: str, k: int) -> list[str]:
        if collection == candidate_coll:
            return candidate_ids[:k]
        return baseline_ids[:k]

    return _retrieve


async def _make_store(tmp_path: Path, job_id: str = "job-1") -> SqliteStore:
    store = SqliteStore(tmp_path / "helix.db")
    await store.__aenter__()
    await store.create_embedding_job(DEFAULT_BASE_MODEL, TrainConfig().to_dict(), job_id=job_id)
    return store


# ---------------------------------------------------------------------------
# candidate_collection name
# ---------------------------------------------------------------------------


def test_candidate_collection_name() -> None:
    assert candidate_collection("abc-123") == "corpus.candidate.abc-123"


# ---------------------------------------------------------------------------
# _bootstrap_ci edge cases
# ---------------------------------------------------------------------------


def test_bootstrap_ci_empty() -> None:
    ci = _bootstrap_ci([], samples=100, seed=0)
    assert ci["mean"] == 0.0
    assert ci["n"] == 0


def test_bootstrap_ci_single_value() -> None:
    ci = _bootstrap_ci([0.75], samples=100, seed=0)
    assert ci["mean"] == pytest.approx(0.75)
    assert ci["ci_low"] == pytest.approx(0.75)
    assert ci["ci_high"] == pytest.approx(0.75)


def test_bootstrap_ci_multiple_values() -> None:
    values = [0.5, 0.6, 0.7, 0.8, 0.9]
    ci = _bootstrap_ci(values, samples=1000, seed=42)
    assert ci["ci_low"] <= ci["mean"] <= ci["ci_high"]
    assert ci["n"] == 5


# ---------------------------------------------------------------------------
# promote_candidate
# ---------------------------------------------------------------------------


async def test_promote_candidate_rejects_empty_examples(tmp_path: Path) -> None:
    store = await _make_store(tmp_path)
    try:
        with pytest.raises(ValueError, match="at least one example"):
            await promote_candidate(
                "ckpt",
                "corpus.jsonl",
                [],
                "job-1",
                checkpoint_uri="ckpt",
                adapter=_StubAdapter(),  # type: ignore[arg-type]
                store=store,
            )
    finally:
        await store.__aexit__(None, None, None)


async def test_promote_candidate_promoted_when_candidate_better(
    tmp_path: Path,
) -> None:
    coll = candidate_collection("job-1")
    adapter = _StubAdapter()
    store = await _make_store(tmp_path)
    try:
        result = await promote_candidate(
            "ckpt",
            "corpus.jsonl",
            _CANARY,
            "job-1",
            checkpoint_uri="ckpt",
            adapter=adapter,  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn(
                baseline_ids=[_NEG_ID],  # baseline misses gold
                candidate_ids=[_GOLD_ID],  # candidate finds gold
                candidate_coll=coll,
            ),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert result.status == "promoted"
    assert result.collection == coll
    assert adapter.aliases.get("corpus.active") == coll


async def test_promote_candidate_archived_when_candidate_worse(tmp_path: Path, corpus: str) -> None:
    coll = candidate_collection("job-1")
    adapter = _StubAdapter()
    store = await _make_store(tmp_path)
    try:
        result = await promote_candidate(
            "ckpt",
            corpus,
            [_EXAMPLE],
            "job-1",
            checkpoint_uri="ckpt",
            adapter=adapter,  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn(
                baseline_ids=[_GOLD_ID],  # baseline finds gold
                candidate_ids=[_NEG_ID],  # candidate misses gold
                candidate_coll=coll,
            ),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert result.status == "archived"
    assert "corpus.active" not in adapter.aliases


async def test_promote_candidate_archives_a_mean_positive_but_non_significant_lift(
    corpus: str,
) -> None:
    """30 questions: 6 Miss->Hit, 4 Hit->Miss. The old mean-only rule would have swapped."""
    canary = [
        Example(
            id=f"q{i}",
            input={"question": f"q{i}"},
            expected_output={"supporting_facts": [{"doc_id": f"g{i}"}]},
        )
        for i in range(30)
    ]
    coll = candidate_collection("job-5")
    adapter = _StubAdapter()

    async def _retrieve(query: str, collection: str, k: int) -> list[str]:
        i = int(query[1:])
        hit = i < 6 if collection == coll else 6 <= i < 10
        return [f"g{i}"] if hit else [_NEG_ID]

    result = await promote_candidate(
        "ckpt",
        corpus,
        canary,
        "job-5",
        checkpoint_uri="ckpt",
        adapter=adapter,  # type: ignore[arg-type]
        index_fn=_make_index_fn(),
        retrieve_fn=_retrieve,
    )

    assert result.metrics["delta_mean"] > 0
    assert result.metrics["paired"]["sign_test_p"] == pytest.approx(0.753906, abs=1e-6)
    assert result.status == "archived"
    assert result.metrics["reason"] == "not_significant"
    assert adapter.aliases == {}


async def test_promote_candidate_archives_over_the_regression_budget_without_a_swap(
    tmp_path: Path,
) -> None:
    """20 Miss->Hit, 5 Hit->Miss: significant, so only the budget can keep the alias."""
    canary = [
        Example(
            id=f"q{i}",
            input={"question": f"what is q{i}"},
            expected_output={"supporting_facts": [{"doc_id": f"g{i}"}]},
        )
        for i in range(30)
    ]
    # g24's passage shares the question's token (semantic_mismatch); the rest share none.
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text(
        "\n".join(
            json.dumps({"id": f"g{i}", "text": f"q{i} facts" if i == 24 else "unrelated"})
            for i in range(30)
        )
    )
    coll = candidate_collection("job-6")

    async def _retrieve(query: str, collection: str, k: int) -> list[str]:
        i = int(query.rsplit("q", 1)[1])
        hit = (i < 20 or i >= 25) if collection == coll else i >= 20
        return [f"g{i}"] if hit else [_NEG_ID]

    async def _promote(adapter: _StubAdapter, config: PromoteConfig) -> PromoteResult:
        return await promote_candidate(
            "ckpt",
            corpus,
            canary,
            "job-6",
            checkpoint_uri="ckpt",
            adapter=adapter,  # type: ignore[arg-type]
            store=store,
            config=config,
            index_fn=_make_index_fn(),
            retrieve_fn=_retrieve,
        )

    budget = PromoteConfig(gate=GateConfig(max_hit_to_miss_per_signature={"lexical_only": 2}))
    adapter = _StubAdapter()
    store = await _make_store(tmp_path, job_id="job-6")
    try:
        result = await _promote(adapter, budget)
        job = await store.get_embedding_job("job-6")
        default = await _promote(_StubAdapter(), PromoteConfig())
    finally:
        await store.__aexit__(None, None, None)

    flips = [{"question_id": f"q{i}", "signature": "lexical_only"} for i in range(20, 24)]
    flips.append({"question_id": "q24", "signature": "semantic_mismatch"})
    assert result.metrics["paired"]["sign_test_p"] < 0.01
    assert (result.status, result.metrics["reason"]) == ("archived", "regression_budget")
    assert result.metrics["gate"]["hit_to_miss"] == flips
    assert adapter.aliases == {}
    assert job is not None and job.status == "archived"
    assert job.metrics is not None and job.metrics["gate"]["hit_to_miss"] == flips
    assert default.status == "promoted"  # no budget by default, and the flips still recorded
    assert default.metrics["gate"]["hit_to_miss"] == flips


@pytest.mark.parametrize(
    ("candidate_ids", "status"),
    [([_GOLD_ID], "promoted"), ([_NEG_ID], "archived")],
)
async def test_canary_reuse_is_recorded_and_warned_but_never_changes_the_decision(
    corpus: str, caplog: pytest.LogCaptureFixture, candidate_ids: list[str], status: str
) -> None:
    """Past max_canary_uses (default 5) the gate warns; promote/archive is the same at 5 and 6."""
    coll = candidate_collection("job-r")
    runs: dict[int, tuple[Any, dict[str, str]]] = {}
    for uses in (5, 6):
        adapter = _StubAdapter()
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="helix.rag.promotion.promote"):
            result = await promote_candidate(
                "ckpt",
                corpus,
                _CANARY,
                "job-r",
                checkpoint_uri="ckpt",
                adapter=adapter,  # type: ignore[arg-type]
                index_fn=_make_index_fn(),
                retrieve_fn=_make_retrieve_fn([_NEG_ID], candidate_ids, coll),
                canary_uses=uses,
                canary_sha256="ab12",
            )
        warned = [r.getMessage() for r in caplog.records if "max_canary_uses" in r.getMessage()]
        gate = result.metrics["gate"]
        assert gate["canary_uses"] == uses
        assert gate["max_canary_uses"] == 5
        assert gate["canary_reuse_exceeded"] is (uses > 5)
        assert gate["canary_sha256"] == "ab12"
        assert bool(warned) is (uses > 5)
        assert result.status == status
        runs[uses] = (result, adapter.aliases)

    (at_limit, at_aliases), (over, over_aliases) = runs[5], runs[6]
    assert over.status == at_limit.status
    assert over.metrics.get("reason") == at_limit.metrics.get("reason")
    assert over.metrics["gate"]["checks"] == at_limit.metrics["gate"]["checks"]
    assert over.metrics["gate"]["passed"] == at_limit.metrics["gate"]["passed"]
    assert over_aliases == at_aliases


async def test_an_unknown_canary_use_count_records_no_verdict_on_reuse() -> None:
    """An orchestrator that predates the count sends none: reuse is unknown, not 'within'."""
    coll = candidate_collection("job-u")
    result = await promote_candidate(
        "ckpt",
        "corpus.jsonl",
        _CANARY,
        "job-u",
        checkpoint_uri="ckpt",
        adapter=_StubAdapter(),  # type: ignore[arg-type]
        index_fn=_make_index_fn(),
        retrieve_fn=_make_retrieve_fn([_NEG_ID], [_GOLD_ID], coll),
    )
    assert result.metrics["gate"]["canary_uses"] is None
    assert result.metrics["gate"]["canary_reuse_exceeded"] is None


def test_file_sha256_hashes_the_file_bytes(tmp_path: Path) -> None:
    path = tmp_path / "eval.jsonl"
    path.write_bytes(b'{"id": "q1"}\n')
    assert file_sha256(path) == hashlib.sha256(b'{"id": "q1"}\n').hexdigest()


async def test_store_counts_canary_uses_by_the_judged_file_sha256(tmp_path: Path) -> None:
    store = await _make_store(tmp_path)
    try:
        for job_id, sha in (("j-a1", "aa"), ("j-a2", "aa"), ("j-b", "bb")):
            await store.create_embedding_job(DEFAULT_BASE_MODEL, {}, job_id=job_id)
            await store.update_embedding_job(job_id, metrics={"gate": {"canary_sha256": sha}})
        # A job that never reached the gate carries no metrics and is not a use.
        await store.create_embedding_job(DEFAULT_BASE_MODEL, {}, job_id="j-mining")
        assert await store.count_canary_uses("aa") == 2
        assert await store.count_canary_uses("bb") == 1
        assert await store.count_canary_uses("cc") == 0
    finally:
        await store.__aexit__(None, None, None)


async def test_promote_candidate_archived_when_tied(tmp_path: Path) -> None:
    """Equal recall → archive (not promoted) — no alias swap without strict lift."""
    coll = candidate_collection("job-1")
    adapter = _StubAdapter()
    store = await _make_store(tmp_path)
    try:
        result = await promote_candidate(
            "ckpt",
            "corpus.jsonl",
            [_EXAMPLE],
            "job-1",
            checkpoint_uri="ckpt",
            adapter=adapter,  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn(
                baseline_ids=[_GOLD_ID],
                candidate_ids=[_GOLD_ID],
                candidate_coll=coll,
            ),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert result.status == "archived"


async def test_promote_candidate_calls_index_fn(tmp_path: Path) -> None:
    recorded: list[tuple[str, str]] = []
    coll = candidate_collection("job-1")
    store = await _make_store(tmp_path)
    try:
        await promote_candidate(
            "ckpt",
            "my_corpus.jsonl",
            [_EXAMPLE],
            "job-1",
            checkpoint_uri="ckpt",
            adapter=_StubAdapter(),  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(recorded),
            retrieve_fn=_make_retrieve_fn([], [], coll),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert recorded == [("my_corpus.jsonl", coll)]


async def test_promote_candidate_updates_job_on_promotion(tmp_path: Path) -> None:
    coll = candidate_collection("job-1")
    store = await _make_store(tmp_path)
    try:
        await promote_candidate(
            "ckpt",
            "corpus.jsonl",
            _CANARY,
            "job-1",
            checkpoint_uri="ckpt",
            adapter=_StubAdapter(),  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn([_NEG_ID], [_GOLD_ID], coll),
        )
        job = await store.get_embedding_job("job-1")
    finally:
        await store.__aexit__(None, None, None)

    assert job is not None
    assert job.status == "promoted"
    assert job.artifact_uri == "ckpt"  # the real checkpoint dir, not a guessed path
    assert job.promoted_at is not None
    assert job.metrics is not None
    assert "before" in job.metrics
    assert "after" in job.metrics
    assert "delta_mean" in job.metrics


async def test_promote_candidate_updates_job_on_archive(tmp_path: Path, corpus: str) -> None:
    coll = candidate_collection("job-1")
    store = await _make_store(tmp_path)
    try:
        await promote_candidate(
            "ckpt",
            corpus,
            [_EXAMPLE],
            "job-1",
            checkpoint_uri="ckpt",
            adapter=_StubAdapter(),  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn([_GOLD_ID], [_NEG_ID], coll),
        )
        job = await store.get_embedding_job("job-1")
    finally:
        await store.__aexit__(None, None, None)

    assert job is not None
    assert job.status == "archived"
    assert job.artifact_uri is None
    assert job.promoted_at is None


async def test_promote_candidate_metrics_structure(tmp_path: Path) -> None:
    coll = candidate_collection("job-1")
    store = await _make_store(tmp_path)
    try:
        result = await promote_candidate(
            "ckpt",
            "corpus.jsonl",
            [_EXAMPLE],
            "job-1",
            checkpoint_uri="ckpt",
            adapter=_StubAdapter(),  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn([_GOLD_ID], [_GOLD_ID], coll),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert set(result.metrics.keys()) == {
        "before",
        "after",
        "delta_mean",
        "gate",
        "paired",
        "deltas",
        "reason",
    }
    assert result.metrics["reason"] == "canary_too_small"  # one question, min_n=30
    for key in ("before", "after"):
        ci = result.metrics[key]
        assert "mean" in ci
        assert "ci_low" in ci
        assert "ci_high" in ci
        assert "n" in ci


async def test_promote_candidate_sets_evaluating_before_indexing(
    tmp_path: Path,
) -> None:
    status_during_index: list[str] = []
    coll = candidate_collection("job-1")
    store = await _make_store(tmp_path)

    async def _instrumented_index(corpus_path: str, collection: str) -> None:
        job = await store.get_embedding_job("job-1")
        if job is not None:
            status_during_index.append(job.status)

    try:
        await promote_candidate(
            "ckpt",
            "corpus.jsonl",
            [_EXAMPLE],
            "job-1",
            checkpoint_uri="ckpt",
            adapter=_StubAdapter(),  # type: ignore[arg-type]
            store=store,
            index_fn=_instrumented_index,
            retrieve_fn=_make_retrieve_fn([_GOLD_ID], [_GOLD_ID], coll),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert status_during_index == ["evaluating"]


async def test_promote_candidate_example_with_no_gold_gives_zero_recall(
    tmp_path: Path,
) -> None:
    """Examples with empty supporting_facts always score 0 — CI should be 0/0."""
    coll = candidate_collection("job-1")
    store = await _make_store(tmp_path)
    try:
        result = await promote_candidate(
            "ckpt",
            "corpus.jsonl",
            [_EXAMPLE_NO_GOLD],
            "job-1",
            checkpoint_uri="ckpt",
            adapter=_StubAdapter(),  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn([_GOLD_ID], [_GOLD_ID], coll),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert result.metrics["before"]["mean"] == pytest.approx(0.0)
    assert result.metrics["after"]["mean"] == pytest.approx(0.0)
    assert result.status == "archived"


async def test_promote_candidate_returns_correct_result_type(
    tmp_path: Path,
) -> None:
    coll = candidate_collection("job-2")
    store = await _make_store(tmp_path, job_id="job-2")
    try:
        result = await promote_candidate(
            "ckpt",
            "corpus.jsonl",
            [_EXAMPLE],
            "job-2",
            checkpoint_uri="ckpt",
            adapter=_StubAdapter(),  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn([_GOLD_ID], [_GOLD_ID], coll),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert isinstance(result, PromoteResult)
    assert result.job_id == "job-2"
    assert result.collection == coll


# ---------------------------------------------------------------------------
# Worker parity: store-less promotion onto a non-default alias
# ---------------------------------------------------------------------------


async def test_promote_candidate_without_store_evaluates_and_swaps_given_alias() -> None:
    """The evaluated alias is the swapped alias, and no store is needed (worker path)."""
    coll = candidate_collection("job-3")
    adapter = _StubAdapter()
    seen: list[str] = []

    async def _retrieve(query: str, collection: str, k: int) -> list[str]:
        seen.append(collection)
        return [_GOLD_ID] if collection == coll else [_NEG_ID]

    result = await promote_candidate(
        "ckpt",
        "corpus.jsonl",
        _CANARY,
        "job-3",
        checkpoint_uri="ckpt",
        adapter=adapter,  # type: ignore[arg-type]
        index_fn=_make_index_fn(),
        retrieve_fn=_retrieve,
        active_alias="corpus.bright.active",
    )

    assert result.status == "promoted"
    assert seen == ["corpus.bright.active"] * 30 + [coll] * 30
    assert adapter.aliases == {"corpus.bright.active": coll}


async def test_promote_candidate_without_a_loadable_checkpoint_archives() -> None:
    """No artifact store: a lifting candidate is never swapped in, and says why."""
    coll = candidate_collection("job-4")
    adapter = _StubAdapter()

    result = await promote_candidate(
        "ckpt",
        "corpus.jsonl",
        _CANARY,
        "job-4",
        checkpoint_uri=None,
        adapter=adapter,  # type: ignore[arg-type]
        index_fn=_make_index_fn(),
        retrieve_fn=_make_retrieve_fn([_NEG_ID], [_GOLD_ID], coll),
    )

    assert result.status == "archived"
    assert result.metrics["reason"] == "no_artifact_store"
    assert result.metrics["delta_mean"] > 0
    assert adapter.aliases == {}


# ---------------------------------------------------------------------------
# prune_candidates
# ---------------------------------------------------------------------------


async def test_prune_candidates_keeps_newest_and_alias_targets() -> None:
    pytest.importorskip("qdrant_client")
    from qdrant_client import AsyncQdrantClient

    from helix.rag.promotion.promote import prune_candidates
    from helix.tools.qdrant_adapter import Point, QdrantAdapter

    adapter = QdrantAdapter(client=AsyncQdrantClient(location=":memory:"))

    async def _make(name: str, indexed_at: float | None, alias: str = "corpus.active") -> None:
        await adapter.create_collection(name, vector_size=2)
        if indexed_at is not None:
            payload = {"doc_id": "d", "alias": alias, "indexed_at": indexed_at}
            await adapter.upsert_to(name, [Point(id=1, vector=[1.0, 0.0], payload=payload)])

    for i in range(6):  # job0 oldest … job5 newest
        await _make(candidate_collection(f"job{i}"), indexed_at=float(i))
    await _make(candidate_collection("unstamped"), indexed_at=None)
    # Another alias's old candidate: its own lock holder owns it, so it is not ours to prune.
    await _make(candidate_collection("other"), indexed_at=-1.0, alias="corpus.bright.active")
    await _make("corpus.base", indexed_at=0.0)
    # job0 is the oldest but live behind an alias: never pruned.
    await adapter.set_alias("corpus.active", candidate_collection("job0"))

    deleted = await prune_candidates(adapter, alias="corpus.active", keep=3)
    remaining = set(await adapter.collection_names())
    await adapter.aclose()

    # Non-target stamped candidates are job1..job5; the newest 3 (job3..job5) stay.
    assert sorted(deleted) == [candidate_collection("job1"), candidate_collection("job2")]
    assert remaining == {
        "corpus.base",
        candidate_collection("unstamped"),
        candidate_collection("other"),
        candidate_collection("job0"),
        candidate_collection("job3"),
        candidate_collection("job4"),
        candidate_collection("job5"),
    }


# ---------------------------------------------------------------------------
# promotion_lock
# ---------------------------------------------------------------------------


async def _interleaving_trace(alias_a: str, alias_b: str, redis: Any = None) -> list[str]:
    import asyncio

    from helix.rag.promotion.lock import promotion_lock

    trace: list[str] = []

    async def _job(name: str, alias: str) -> None:
        async with promotion_lock(alias, redis):
            trace.append(f"{name}:evaluate")
            await asyncio.sleep(0.05)
            trace.append(f"{name}:swap")

    await asyncio.gather(_job("a", alias_a), _job("b", alias_b))
    return trace


async def test_promotion_lock_serializes_same_alias_without_redis() -> None:
    trace = await _interleaving_trace("lock.same", "lock.same")
    assert trace in (
        ["a:evaluate", "a:swap", "b:evaluate", "b:swap"],
        ["b:evaluate", "b:swap", "a:evaluate", "a:swap"],
    )


async def test_promotion_lock_does_not_block_other_aliases() -> None:
    trace = await _interleaving_trace("lock.x", "lock.y")
    assert trace[:2] == ["a:evaluate", "b:evaluate"]


class _FakeRedisLock:
    """In-memory stand-in for redis.asyncio.lock.Lock; one shared asyncio.Lock per key."""

    def __init__(self, held: dict[str, Any], name: str, calls: list[str]) -> None:
        import asyncio

        self.name, self._calls = name, calls
        self._lock: asyncio.Lock = held.setdefault(name, asyncio.Lock())

    async def acquire(self) -> bool:
        await self._lock.acquire()
        self._calls.append("acquire")
        return True

    async def reacquire(self) -> bool:
        self._calls.append("reacquire")
        return True

    async def release(self) -> None:
        self._lock.release()
        self._calls.append("release")


class _FakeRedis:
    def __init__(self) -> None:
        self.held: dict[str, Any] = {}
        self.calls: list[str] = []
        self.lock_kwargs: dict[str, Any] = {}

    def lock(self, name: str, **kwargs: Any) -> _FakeRedisLock:
        self.lock_kwargs = {"name": name, **kwargs}
        return _FakeRedisLock(self.held, name, self.calls)


async def test_promotion_lock_redis_serializes_and_renews() -> None:
    import asyncio

    from helix.rag.promotion.lock import promotion_lock

    redis = _FakeRedis()
    trace = await _interleaving_trace("corpus.r", "corpus.r", redis)
    assert trace in (
        ["a:evaluate", "a:swap", "b:evaluate", "b:swap"],
        ["b:evaluate", "b:swap", "a:evaluate", "a:swap"],
    )
    assert redis.lock_kwargs["name"] == "helix:promote:corpus.r"

    redis.calls.clear()
    async with promotion_lock("corpus.r", redis, ttl_s=0.03):  # type: ignore[arg-type]
        await asyncio.sleep(0.05)  # > ttl/3: the renewer must have extended the lease
    assert redis.calls[0] == "acquire" and redis.calls[-1] == "release"
    assert "reacquire" in redis.calls


@pytest.mark.parametrize("checkpoint_uri", ["s3://helix-blobs/artifacts/j.tar.gz", None])
async def test_default_index_fn_stamps_alias_indexed_at_and_manifest(
    checkpoint_uri: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every candidate point carries alias + indexed_at (pruning) and checkpoint_uri (serving)."""
    import helix.rag.chunker as chunker
    import helix.tools.embedder as embedder_mod
    from helix.rag.chunker import Chunk
    from helix.rag.promotion.promote import PromoteConfig, _make_default_index_fn

    class _StubEmbedder:
        def __init__(self, **_: Any) -> None:
            pass

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embedder_mod, "Embedder", _StubEmbedder)
    monkeypatch.setattr(
        chunker,
        "chunk_document",
        lambda doc_id, text, source: [Chunk(f"{doc_id}#0", doc_id, text, source, 1)],
    )
    corpus = tmp_path / "corpus.jsonl"
    corpus.write_text('{"id": "d1", "text": "t", "source": "s"}\n', encoding="utf-8")

    upserted: list[Any] = []

    class _Adapter:
        async def create_collection(self, *a: Any, **kw: Any) -> None:
            pass

        async def upsert_to(self, collection: str, points: list[Any]) -> None:
            upserted.extend(points)

    index = _make_default_index_fn(
        "ckpt",
        _Adapter(),  # type: ignore[arg-type]
        PromoteConfig(),
        "corpus.x",
        checkpoint_uri,
    )
    await index(str(corpus), "corpus.candidate.j")

    assert upserted
    for point in upserted:
        assert point.payload["alias"] == "corpus.x"
        assert isinstance(point.payload["indexed_at"], float)
        # No artifact: no manifest, so serving fails closed if the candidate went live anyway.
        assert point.payload.get("checkpoint_uri") == checkpoint_uri


class _BlipLock:
    name = "helix:promote:a"

    def __init__(self, fail_on: str) -> None:
        self.fail_on = fail_on
        self.renewals = 0

    async def acquire(self) -> bool:
        return True

    async def reacquire(self) -> bool:
        from redis.exceptions import ConnectionError as RedisConnError

        self.renewals += 1
        if self.fail_on == "reacquire":
            raise RedisConnError("redis blip")
        return True

    async def release(self) -> None:
        from redis.exceptions import ConnectionError as RedisConnError

        if self.fail_on == "release":
            raise RedisConnError("redis down")


@pytest.mark.parametrize("fail_on", ["reacquire", "release"])
async def test_promotion_lock_survives_redis_blip_after_the_swap(fail_on: str) -> None:
    """A Redis error after the body (the swap) has landed must not fail the job."""
    import asyncio

    from helix.rag.promotion.lock import promotion_lock

    lock = _BlipLock(fail_on)

    class _Redis:
        def lock(self, name: str, **kw: Any) -> _BlipLock:
            return lock

    swapped = False
    async with promotion_lock("a", _Redis(), ttl_s=0.03):  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        swapped = True
    assert swapped
    if fail_on == "reacquire":
        assert lock.renewals >= 2, "renewer must keep retrying after a blip"


async def test_promote_candidate_aborts_swap_when_before_promote_returns_false(
    corpus: str, tmp_path: Path
) -> None:
    import asyncio

    coll = candidate_collection("job-cancel")
    adapter = _StubAdapter()
    store = await _make_store(tmp_path, job_id="job-cancel")
    try:
        result = await promote_candidate(
            "ckpt",
            corpus,
            _CANARY,
            "job-cancel",
            checkpoint_uri="ckpt",
            adapter=adapter,  # type: ignore[arg-type]
            store=store,
            index_fn=_make_index_fn(),
            retrieve_fn=_make_retrieve_fn([_NEG_ID], [_GOLD_ID], coll),
            before_promote=lambda: asyncio.sleep(0, result=False),
        )
    finally:
        await store.__aexit__(None, None, None)

    assert result.status == "archived"
    assert result.metrics["reason"] == "cancelled"
    assert adapter.aliases == {}
