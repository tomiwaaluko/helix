"""Unit tests for the handle_finetune_job worker handler.

Stubs out mine_from_clickhouse, train_embedding, promote_candidate, and the
promotion backends so the tests run without ClickHouse, Qdrant, or a GPU.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from helix.logging import SpanLogger
from helix.rag.miner.miner import FailureCase
from helix.rag.promotion.promote import PromoteResult
from helix.rag.trainer.train import DEFAULT_TRAIN_CONFIG, TrainConfig, TrainResult
from helix.worker.__main__ import _run_finetune_job, main

_CASE = FailureCase(
    example_id="ex-001",
    span_id="sp-001",
    query="Who was the first president?",
    gold_doc_id="doc-wash",
    gold_text="George Washington was the first president.",
    retrieved_top_k=[{"doc_id": "doc-lincoln", "score": 0.8, "rank": 1}],
    hard_negatives=["doc-lincoln"],
    signature="exact_match_miss",
)

_TRIPLET = MagicMock()
_TRAIN_RESULT = TrainResult(
    base_model="nomic-ai/nomic-embed-text-v1.5",
    output_dir="/tmp/finetune-test-job",
    triplets_count=3,
    config=TrainConfig(),
)
_PROMOTE_RESULT = PromoteResult(
    job_id="test-job",
    status="promoted",
    collection="corpus.candidate.test-job",
    metrics={"before": {"mean": 0.72}, "after": {"mean": 0.81}},
)


@pytest.fixture()
def span_logger() -> SpanLogger:
    return SpanLogger()


@pytest.mark.asyncio
async def test_run_finetune_job_promoted(tmp_path: Any, span_logger: SpanLogger) -> None:
    """Full mine→train→promote path returns the right output dict when promoted."""
    with (
        patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine,
        patch("helix.worker.__main__.build_triplets", return_value=[_TRIPLET, _TRIPLET, _TRIPLET]),
        patch("helix.worker.__main__.train_embedding", return_value=_TRAIN_RESULT),
        patch("helix.worker.__main__.promote_candidate", new_callable=AsyncMock) as mock_promote,
        patch("helix.worker.__main__.QdrantAdapter"),
        patch("helix.worker.__main__.build_promotion_backends", return_value=(None, None)),
        patch("helix.worker.__main__.prune_candidates", new_callable=AsyncMock),
        patch("helix.worker.__main__.load_dataset", return_value=[MagicMock()]),
        patch.dict(
            "os.environ",
            {"HELIX_CORPUS_PATH": "data/corpus.jsonl", "QDRANT_URL": "http://localhost:6333"},
        ),
    ):
        mock_mine.return_value = [_CASE]
        mock_promote.return_value = _PROMOTE_RESULT

        result = await _run_finetune_job(
            job_id="test-job",
            train_split="evals/datasets/hotpotqa_train_1000.jsonl",
            eval_split="evals/datasets/hotpotqa_dev_100.jsonl",
            ch_http_url="http://localhost:8123",
            models_dir=str(tmp_path),
            span_logger=span_logger,
        )

    assert result["job_id"] == "test-job"
    assert result["outcome"] == "promoted"
    assert result["failures"] == 1
    assert result["triplets"] == 3
    assert result["before_recall"] == pytest.approx(0.72)
    assert result["after_recall"] == pytest.approx(0.81)
    # No S3 configured (BlobStore.from_env returns None) → no artifact_uri key.
    assert "artifact_uri" not in result
    # Same batch-4 config as the CLI, and the store-less promote evaluates corpus.active.
    assert result["config"]["batch_size"] == 4
    assert mock_promote.await_args.kwargs["active_alias"] == "corpus.active"
    assert "store" not in mock_promote.await_args.kwargs


@pytest.mark.asyncio
async def test_run_finetune_job_uploads_artifact(tmp_path: Any, span_logger: SpanLogger) -> None:
    """When S3 is configured, the checkpoint is tarred + uploaded and the URI returned."""
    output_dir = tmp_path / "art-job"
    output_dir.mkdir()
    (output_dir / "model.bin").write_bytes(b"weights")

    blob = MagicMock()
    blob.put_artifact = AsyncMock(return_value="s3://helix-blobs/artifacts/art-job.tar.gz")

    with (
        patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine,
        patch("helix.worker.__main__.build_triplets", return_value=[_TRIPLET]),
        patch("helix.worker.__main__.train_embedding", return_value=_TRAIN_RESULT),
        patch("helix.worker.__main__.promote_candidate", new_callable=AsyncMock) as mock_promote,
        patch("helix.worker.__main__.QdrantAdapter"),
        patch("helix.worker.__main__.build_promotion_backends", return_value=(None, None)),
        patch("helix.worker.__main__.prune_candidates", new_callable=AsyncMock),
        patch("helix.worker.__main__.load_dataset", return_value=[MagicMock()]),
        patch("helix.worker.__main__.BlobStore.from_env", return_value=blob),
        patch.dict("os.environ", {"S3_ENDPOINT": "http://localhost:9100"}),
    ):
        mock_mine.return_value = [_CASE]
        mock_promote.return_value = _PROMOTE_RESULT

        result = await _run_finetune_job(
            job_id="art-job",
            train_split="t.jsonl",
            eval_split="e.jsonl",
            ch_http_url="http://localhost:8123",
            models_dir=str(tmp_path),
            span_logger=span_logger,
        )

    assert result["artifact_uri"] == "s3://helix-blobs/artifacts/art-job.tar.gz"
    blob.put_artifact.assert_awaited_once()
    # The uploaded payload is a non-empty gzip tarball.
    uploaded_bytes = blob.put_artifact.await_args.args[0]
    assert isinstance(uploaded_bytes, bytes) and len(uploaded_bytes) > 0
    # Once uploaded, the local checkpoint is removed.
    assert not output_dir.exists()


@pytest.mark.asyncio
async def test_run_finetune_job_no_failures(span_logger: SpanLogger) -> None:
    """Returns no_failures when mine_from_clickhouse returns empty list."""
    with patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine:
        mock_mine.return_value = []
        result = await _run_finetune_job(
            job_id="job-nf",
            train_split="train.jsonl",
            eval_split="eval.jsonl",
            ch_http_url="http://localhost:8123",
            span_logger=span_logger,
        )

    assert result["outcome"] == "no_failures"
    assert result["failures"] == 0
    assert result["triplets"] == 0


@pytest.mark.asyncio
async def test_run_finetune_job_no_clickhouse_url(span_logger: SpanLogger) -> None:
    """Raises RuntimeError when CLICKHOUSE_HTTP_URL is not set."""
    with pytest.raises(RuntimeError, match="CLICKHOUSE_HTTP_URL"):
        await _run_finetune_job(
            job_id="job-nc",
            train_split="train.jsonl",
            eval_split="eval.jsonl",
            ch_http_url=None,
            span_logger=span_logger,
        )


def test_main_reads_orchestrator_and_nats_from_env() -> None:
    """Deployed pods pass endpoints via env, not CLI flags (Helm sets only --pool)."""
    with patch("helix.worker.__main__._run", new_callable=AsyncMock) as mock_run:
        result = CliRunner().invoke(
            main,
            ["--pool", "finetune_job"],
            env={
                "HELIX_ORCHESTRATOR_GRPC_URL": "grpc://helix-orchestrator:50051",
                "NATS_URL": "nats://helix-nats:4222",
            },
        )

    assert result.exit_code == 0, result.output
    kwargs = mock_run.call_args.kwargs
    assert kwargs["orchestrator"] == "grpc://helix-orchestrator:50051"
    assert kwargs["nats_url"] == "nats://helix-nats:4222"


@contextmanager
def _stub_pipeline(train: Any) -> Iterator[AsyncMock]:
    """Patch every heavy dependency of _run_finetune_job; yields the promote mock."""
    with ExitStack() as stack:
        mine = stack.enter_context(
            patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock)
        )
        mine.return_value = [_CASE]
        stack.enter_context(patch("helix.worker.__main__.build_triplets", return_value=[_TRIPLET]))
        stack.enter_context(patch("helix.worker.__main__.train_embedding", side_effect=train))
        promote = stack.enter_context(
            patch("helix.worker.__main__.promote_candidate", new_callable=AsyncMock)
        )
        promote.return_value = _PROMOTE_RESULT
        stack.enter_context(patch("helix.worker.__main__.QdrantAdapter"))
        stack.enter_context(
            patch("helix.worker.__main__.build_promotion_backends", return_value=(None, None))
        )
        stack.enter_context(patch("helix.worker.__main__.prune_candidates", new_callable=AsyncMock))
        stack.enter_context(patch("helix.worker.__main__.load_dataset", return_value=[MagicMock()]))
        yield promote


@pytest.mark.asyncio
async def test_run_finetune_job_swaps_the_requested_alias(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    """corpus_alias=X is both evaluated and swapped (not corpus.active)."""
    with _stub_pipeline(lambda *a, **kw: _TRAIN_RESULT) as mock_promote:
        await _run_finetune_job(
            job_id="alias-job",
            train_split="t.jsonl",
            eval_split="e.jsonl",
            corpus_alias="corpus.bright.active",
            ch_http_url="http://localhost:8123",
            models_dir=str(tmp_path),
            span_logger=span_logger,
        )
    kwargs = mock_promote.await_args.kwargs
    assert kwargs["active_alias"] == "corpus.bright.active"
    assert kwargs["checkpoint_dir"] == str(tmp_path / "alias-job")


@pytest.mark.asyncio
async def test_run_finetune_job_trains_with_shared_config(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    seen: dict[str, Any] = {}

    def _train(triplets: Any, output_dir: str, *, config: TrainConfig) -> TrainResult:
        seen["config"] = config
        return _TRAIN_RESULT

    with _stub_pipeline(_train):
        await _run_finetune_job(
            job_id="cfg-job",
            train_split="t.jsonl",
            eval_split="e.jsonl",
            ch_http_url="http://localhost:8123",
            models_dir=str(tmp_path),
            span_logger=span_logger,
        )
    assert seen["config"] is DEFAULT_TRAIN_CONFIG
    assert DEFAULT_TRAIN_CONFIG.batch_size == 4


def test_main_resolves_models_dir_to_absolute() -> None:
    """A relative HELIX_MODELS_DIR is resolved once at startup, not per-job against CWD."""
    with patch("helix.worker.__main__._run", new_callable=AsyncMock) as mock_run:
        result = CliRunner().invoke(main, [], env={"HELIX_MODELS_DIR": "rel/models"})

    assert result.exit_code == 0, result.output
    models_dir = mock_run.call_args.kwargs["models_dir"]
    assert Path(models_dir).is_absolute() and models_dir.endswith("rel/models")


@pytest.mark.asyncio
async def test_training_does_not_stall_the_event_loop(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    """A slow (blocking) train fn must leave the loop free for heartbeats."""

    def _slow_train(*args: Any, **kwargs: Any) -> TrainResult:
        time.sleep(1.5)  # stands in for a blocking sentence-transformers fit
        return _TRAIN_RESULT

    max_gap = 0.0
    stop = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal max_gap
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.05)
            now = time.monotonic()
            max_gap = max(max_gap, now - last)
            last = now

    with _stub_pipeline(_slow_train):
        ticker = asyncio.create_task(_heartbeat())
        await asyncio.sleep(0.1)  # let the ticker start before training blocks
        await _run_finetune_job(
            job_id="lag-job",
            train_split="t.jsonl",
            eval_split="e.jsonl",
            ch_http_url="http://localhost:8123",
            models_dir=str(tmp_path),
            span_logger=span_logger,
        )
        stop.set()
        await ticker

    assert max_gap < 1.0, f"event loop stalled for {max_gap:.2f}s during training"


def test_cli_and_worker_share_promotion_backends_and_train_config() -> None:
    """One source of truth: both paths build the canary and train config identically."""
    import helix.cli as cli_mod
    import helix.worker.__main__ as worker_mod

    assert cli_mod.build_promotion_backends is worker_mod.build_promotion_backends
    batch_opt = next(p for p in cli_mod.finetune.params if p.name == "batch_size")
    assert batch_opt.default == DEFAULT_TRAIN_CONFIG.batch_size
