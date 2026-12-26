"""Unit tests for the handle_finetune_job worker handler.

Stubs out mine_from_clickhouse, train_embedding, promote_candidate, and the
promotion backends so the tests run without ClickHouse, Qdrant, or a GPU.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import shutil
import tarfile
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
from click.testing import CliRunner

from helix.logging import SpanLogger
from helix.rag.embedder_resolver import EmbedderResolver
from helix.rag.miner.miner import FailureCase
from helix.rag.promotion.promote import GateConfig, PromoteResult
from helix.rag.trainer.train import DEFAULT_TRAIN_CONFIG, TrainConfig, TrainResult
from helix.runtime.remote_engine import _current_task, _TaskCtx
from helix.worker.__main__ import _run, _run_finetune_job, main
from helix.worker.data import DEFAULT_DATA_DIR, DataPaths, split_name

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
    output_dir="/tmp/finetune-00000000-0000-4000-8000-000000000001",
    triplets_count=3,
    config=TrainConfig(),
)
_PROMOTE_RESULT = PromoteResult(
    job_id="00000000-0000-4000-8000-000000000001",
    status="promoted",
    collection="corpus.candidate.00000000-0000-4000-8000-000000000001",
    metrics={"before": {"mean": 0.72}, "after": {"mean": 0.81}},
)


@contextmanager
def _fake_qdrant() -> Iterator[MagicMock]:
    """Qdrant whose alias targets a base collection (no manifest); the base model is a stub."""
    with (
        patch("helix.worker.__main__.QdrantAdapter") as qdrant,
        patch("helix.cli._build_embedder", return_value=MagicMock()),
    ):
        adapter = qdrant.return_value
        adapter.alias = "corpus.active"
        adapter.alias_target = AsyncMock(return_value="corpus.base")
        adapter.first_payload = AsyncMock(return_value=None)
        yield adapter


@pytest.fixture()
def span_logger() -> SpanLogger:
    return SpanLogger()


_EXAMPLE = {
    "id": "ex-001",
    "input": {"question": "Who was the first president?"},
    "expected_output": {"supporting_facts": [{"doc_id": "doc-wash"}]},
}


def _data(root: Path) -> DataPaths:
    """A data root holding the train/eval splits and a corpus; checkpoints land in ``root``."""
    (root / "datasets").mkdir(exist_ok=True)
    for split in ("train", "eval"):
        (root / "datasets" / f"{split}.jsonl").write_text(json.dumps(_EXAMPLE) + "\n")
    (root / "corpus.jsonl").write_text(json.dumps({"id": "doc-wash", "text": "Washington."}))
    return DataPaths.resolve(root, models=str(root))


@pytest.mark.asyncio
async def test_run_finetune_job_promoted(tmp_path: Any, span_logger: SpanLogger) -> None:
    """Full mine→train→promote path returns the right output dict when promoted."""
    with (
        patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine,
        patch(
            "helix.worker.__main__.build_triplets", return_value=[_TRIPLET, _TRIPLET, _TRIPLET]
        ) as mock_triplets,
        patch("helix.worker.__main__.train_embedding", return_value=_TRAIN_RESULT),
        patch("helix.worker.__main__.promote_candidate", new_callable=AsyncMock) as mock_promote,
        _fake_qdrant(),
        patch("helix.worker.__main__.build_promotion_backends", return_value=(None, None)),
        patch("helix.worker.__main__.prune_candidates", new_callable=AsyncMock),
        patch("helix.worker.__main__._warm_models"),
        patch.dict("os.environ", {"QDRANT_URL": "http://localhost:6333"}),
    ):
        mock_mine.return_value = [_CASE]
        mock_promote.return_value = _PROMOTE_RESULT

        result = await _run_finetune_job(
            job_id="00000000-0000-4000-8000-000000000001",
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )

    assert result["job_id"] == "00000000-0000-4000-8000-000000000001"
    assert result["outcome"] == "promoted"
    assert result["failures"] == 1
    assert result["triplets"] == 3
    assert result["before_recall"] == pytest.approx(0.72)
    assert result["after_recall"] == pytest.approx(0.81)
    # No S3 configured (BlobStore.from_env returns None) → no artifact_uri key, and promotion
    # is told there is no loadable checkpoint (so it refuses a swap).
    assert "artifact_uri" not in result
    assert mock_promote.await_args.kwargs["checkpoint_uri"] is None
    # Same batch-4 config as the CLI, and the store-less promote evaluates corpus.active.
    assert result["config"]["batch_size"] == 4
    assert mock_promote.await_args.kwargs["active_alias"] == "corpus.active"
    assert "store" not in mock_promote.await_args.kwargs
    # The labelled train split and the corpus (id → text) reach the miner and the triplets.
    corpus = {"doc-wash": "Washington."}
    assert [e.id for e in mock_mine.await_args.kwargs["train_dataset"]] == ["ex-001"]
    assert mock_mine.await_args.kwargs["corpus"] == corpus
    assert mock_triplets.call_args.args[1] == corpus


@pytest.mark.asyncio
async def test_run_finetune_job_uploads_artifact(tmp_path: Any, span_logger: SpanLogger) -> None:
    """When S3 is configured, the checkpoint is tarred + uploaded and the URI returned."""
    job_id = "00000000-0000-4000-8000-000000000002"

    def train(triplets: Any, output_dir: str, **_: Any) -> TrainResult:
        path = Path(output_dir)
        path.mkdir()
        (path / "model.bin").write_bytes(b"weights")
        return _TRAIN_RESULT

    blob = MagicMock()
    blob.put_artifact = AsyncMock(
        side_effect=lambda data, checkpoint_id: f"s3://helix-blobs/artifacts/{checkpoint_id}.tar.gz"
    )

    with (
        patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine,
        patch("helix.worker.__main__.build_triplets", return_value=[_TRIPLET]),
        patch("helix.worker.__main__.train_embedding", side_effect=train),
        patch("helix.worker.__main__.promote_candidate", new_callable=AsyncMock) as mock_promote,
        _fake_qdrant(),
        patch("helix.worker.__main__.build_promotion_backends", return_value=(None, None)),
        patch("helix.worker.__main__.prune_candidates", new_callable=AsyncMock),
        patch("helix.worker.__main__._warm_models"),
        patch("helix.worker.__main__.load_dataset", return_value=[MagicMock()]),
        patch("helix.worker.__main__.BlobStore.from_env", return_value=blob),
        patch.dict("os.environ", {"S3_ENDPOINT": "http://localhost:9100"}),
    ):
        mock_mine.return_value = [_CASE]
        mock_promote.return_value = _PROMOTE_RESULT

        result = await _run_finetune_job(
            job_id=job_id,
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )

    blob.put_artifact.assert_awaited_once()
    uploaded_bytes, checkpoint_id = blob.put_artifact.await_args.args
    assert checkpoint_id.startswith(f"{job_id}.")
    assert result["artifact_uri"] == f"s3://helix-blobs/artifacts/{checkpoint_id}.tar.gz"
    kwargs = mock_promote.await_args.kwargs
    assert kwargs["checkpoint_uri"] == result["artifact_uri"]
    assert kwargs["collection"] == f"corpus.candidate.{checkpoint_id}"
    with tarfile.open(fileobj=io.BytesIO(uploaded_bytes), mode="r:gz") as tar:
        weights = tar.extractfile(f"{checkpoint_id}/model.bin")
        assert weights is not None and weights.read() == b"weights"
    # Once uploaded, the local checkpoint is removed.
    assert not (tmp_path / checkpoint_id).exists()


@pytest.mark.asyncio
async def test_run_finetune_job_mines_real_traces_into_training(
    tmp_path: Path, span_logger: SpanLogger
) -> None:
    """Real miner and triplet builder over faked ClickHouse rows; only training and promotion
    are patched. A seeded production miss of a train question reaches train_embedding."""
    data = _data(tmp_path)
    wrong = [f"doc-wrong-{i}" for i in range(6)]
    corpus = [{"id": "doc-wash", "text": "Washington."}] + [{"id": d, "text": d} for d in wrong]
    data.corpus.write_text("\n".join(json.dumps(d) for d in corpus) + "\n")
    question = _EXAMPLE["input"]["question"]  # type: ignore[index]

    async def _fake_ch(url: str, sql: str) -> list[dict[str, Any]]:
        assert "INTERVAL 3 DAY" in sql  # the job's mining window reaches both queries
        if not sql.startswith("SELECT trace_id, span_id"):
            return [{"trace_id": "t-prod", "question": question}]
        miss = [{"passage_id": d, "score": 0.9, "rank": r} for r, d in enumerate(wrong, 1)]
        return [{"trace_id": "t-prod", "span_id": "s-prod", "query": question, "results": miss}]

    # 5 is above the miner's own default cap of 4, so both the miner and the triplets use it.
    config = TrainConfig(negatives_per_query=5)
    with (
        patch("helix.rag.miner.miner._ch_query", _fake_ch),
        patch("helix.worker.__main__.DEFAULT_TRAIN_CONFIG", config),
        patch("helix.worker.__main__.train_embedding", return_value=_TRAIN_RESULT) as mock_train,
        patch("helix.worker.__main__.promote_candidate", new_callable=AsyncMock) as mock_promote,
        _fake_qdrant(),
        patch("helix.worker.__main__.build_promotion_backends", return_value=(None, None)),
        patch("helix.worker.__main__.prune_candidates", new_callable=AsyncMock),
        patch("helix.worker.__main__._warm_models"),
        patch.dict("os.environ", {"QDRANT_URL": "http://localhost:6333"}),
    ):
        mock_promote.return_value = _PROMOTE_RESULT
        result = await _run_finetune_job(
            job_id="00000000-0000-4000-8000-000000000009",
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            mine_window_days=3,
            data=data,
            span_logger=span_logger,
        )

    triplets = mock_train.call_args.args[0]
    assert len(triplets) == 1
    assert "Washington." in triplets[0].positive
    assert len(triplets[0].negatives) == 5
    assert result["failures"] == 1
    assert result["outcome"] == "promoted"


@pytest.mark.asyncio
async def test_run_finetune_job_no_failures(tmp_path: Path, span_logger: SpanLogger) -> None:
    """Returns no_failures when mine_from_clickhouse returns empty list."""
    with patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine:
        mock_mine.return_value = []
        result = await _run_finetune_job(
            job_id="00000000-0000-4000-8000-000000000003",
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )

    assert result["outcome"] == "no_failures"
    assert result["failures"] == 0
    assert result["triplets"] == 0


@pytest.mark.asyncio
async def test_run_finetune_job_no_triplets_never_reports_training(
    tmp_path: Path, span_logger: SpanLogger
) -> None:
    """The "training" phase is reported only once there are triplets to train on."""
    with (
        patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine,
        patch("helix.worker.__main__.build_triplets", return_value=[]),
        patch("helix.worker.__main__.emit_task_checkpoint", new_callable=AsyncMock) as checkpoint,
    ):
        mock_mine.return_value = [_CASE]
        result = await _run_finetune_job(
            job_id="00000000-0000-4000-8000-000000000010",
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )

    assert result["outcome"] == "no_triplets"
    assert [c.args for c in checkpoint.await_args_list] == [("mining",)]


@pytest.mark.asyncio
async def test_run_finetune_job_rejects_a_bad_mining_window_before_mining(
    tmp_path: Path, span_logger: SpanLogger
) -> None:
    with (
        patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine,
        pytest.raises(ValueError, match="mine_window_days"),
    ):
        await _run_finetune_job(
            job_id="00000000-0000-4000-8000-000000000011",
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            mine_window_days=0,
            data=_data(tmp_path),
            span_logger=span_logger,
        )
    mock_mine.assert_not_called()


@pytest.mark.asyncio
async def test_run_finetune_job_no_clickhouse_url(tmp_path: Path, span_logger: SpanLogger) -> None:
    """Raises RuntimeError when CLICKHOUSE_HTTP_URL is not set."""
    with pytest.raises(RuntimeError, match="CLICKHOUSE_HTTP_URL"):
        await _run_finetune_job(
            job_id="00000000-0000-4000-8000-000000000004",
            train_split="train",
            eval_split="eval",
            ch_http_url=None,
            data=_data(tmp_path),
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
                "HELIX_MODELS_DIR": "/models",
            },
        )

    assert result.exit_code == 0, result.output
    kwargs = mock_run.call_args.kwargs
    assert kwargs["orchestrator"] == "grpc://helix-orchestrator:50051"
    assert kwargs["nats_url"] == "nats://helix-nats:4222"
    assert kwargs["data"].models == Path("/models")


def test_main_data_paths_default_to_the_repo_data_dir() -> None:
    """One absolute root, independent of the CWD (`make worker` runs from worker/)."""
    env = dict.fromkeys(("HELIX_DATA_DIR", "BM25_PATH", "HELIX_CORPUS_PATH", "HELIX_MODELS_DIR"))
    with patch("helix.worker.__main__._run", new_callable=AsyncMock) as mock_run:
        result = CliRunner().invoke(main, ["--pool", "finetune_job"], env=env)

    assert result.exit_code == 0, result.output
    data = mock_run.call_args.kwargs["data"]
    assert DEFAULT_DATA_DIR.is_absolute() and DEFAULT_DATA_DIR.name == "data"
    assert (DEFAULT_DATA_DIR.parent / "worker" / "helix" / "worker" / "data.py").is_file()
    assert data == DataPaths(
        root=DEFAULT_DATA_DIR,
        bm25=DEFAULT_DATA_DIR / "bright_bm25_index.pkl",
        corpus=DEFAULT_DATA_DIR / "corpus.jsonl",
        models=DEFAULT_DATA_DIR / "models",
    )


def test_main_explicit_path_variables_win_over_the_data_dir(tmp_path: Path) -> None:
    env = {
        "HELIX_DATA_DIR": str(tmp_path / "root"),
        "BM25_PATH": str(tmp_path / "b.pkl"),
        "HELIX_CORPUS_PATH": str(tmp_path / "c.jsonl"),
        "HELIX_MODELS_DIR": None,
    }
    with patch("helix.worker.__main__._run", new_callable=AsyncMock) as mock_run:
        result = CliRunner().invoke(main, [], env=env)

    assert result.exit_code == 0, result.output
    data = mock_run.call_args.kwargs["data"]
    assert (data.bm25, data.corpus) == (tmp_path / "b.pkl", tmp_path / "c.jsonl")
    assert data.models == tmp_path / "root" / "models"


def test_main_missing_bm25_index_fails_readably(tmp_path: Path) -> None:
    env = {"HELIX_DATA_DIR": str(tmp_path), "BM25_PATH": None, "REDIS_URL": None}
    env["S3_ENDPOINT"] = None
    result = CliRunner().invoke(main, [], env=env)

    assert result.exit_code == 1
    assert "BM25 index not found (expected at BM25_PATH or HELIX_DATA_DIR/" in result.output
    assert str(tmp_path) not in result.output
    assert "Traceback" not in result.output


def test_main_s3_endpoint_without_credentials_fails_readably() -> None:
    env = {"S3_ENDPOINT": "http://localhost:9100", "S3_ACCESS_KEY": None, "S3_SECRET_KEY": None}
    env["REDIS_URL"] = None
    result = CliRunner().invoke(main, [], env=env)

    assert result.exit_code == 1
    assert "S3_ENDPOINT is set but S3_ACCESS_KEY or S3_SECRET_KEY is empty" in result.output
    assert "Traceback" not in result.output


def test_main_reads_the_promotion_gate_from_the_environment() -> None:
    env = {"HELIX_GATE_ALPHA": "0.05", "HELIX_GATE_MIN_N": "40", "HELIX_GATE_MIN_EFFECT": None}
    with patch("helix.worker.__main__._run", new_callable=AsyncMock) as mock_run:
        result = CliRunner().invoke(main, [], env=env)

    assert result.exit_code == 0, result.output
    assert mock_run.call_args.kwargs["gate"] == GateConfig(alpha=0.05, min_n=40)


def test_main_invalid_gate_fails_readably_before_starting() -> None:
    with patch("helix.worker.__main__._run", new_callable=AsyncMock) as mock_run:
        result = CliRunner().invoke(main, [], env={"HELIX_GATE_ALPHA": "1.5"})

    assert result.exit_code == 1
    assert "promotion gate: gate alpha must be in (0, 1), got 1.5" in result.output
    assert "Traceback" not in result.output
    mock_run.assert_not_called()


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
        stack.enter_context(_fake_qdrant())
        stack.enter_context(
            patch("helix.worker.__main__.build_promotion_backends", return_value=(None, None))
        )
        stack.enter_context(patch("helix.worker.__main__.prune_candidates", new_callable=AsyncMock))
        stack.enter_context(patch("helix.worker.__main__._warm_models"))
        stack.enter_context(patch("helix.worker.__main__.load_dataset", return_value=[MagicMock()]))
        yield promote


@pytest.mark.asyncio
async def test_run_finetune_job_swaps_the_requested_alias(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    """corpus_alias=X is both evaluated and swapped (not corpus.active)."""
    with _stub_pipeline(lambda *a, **kw: _TRAIN_RESULT) as mock_promote:
        await _run_finetune_job(
            job_id="00000000-0000-4000-8000-000000000005",
            train_split="train",
            eval_split="eval",
            corpus_alias="corpus.bright.active",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )
    kwargs = mock_promote.await_args.kwargs
    assert kwargs["active_alias"] == "corpus.bright.active"
    checkpoint = Path(kwargs["checkpoint_dir"])
    assert checkpoint.parent == tmp_path
    assert checkpoint.name.startswith("00000000-0000-4000-8000-000000000005.")


@pytest.mark.asyncio
async def test_run_finetune_job_reports_why_a_lifting_candidate_was_archived(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    gate = {
        "gate": {
            "passed": True,
            "hit_to_miss": [{"question_id": "q7", "signature": "ambiguous"}],
            "canary_uses": 6,
            "max_canary_uses": 5,
            "canary_reuse_exceeded": True,
            "canary_sha256": "ab12",
        },
        "paired": {"sign_test_p": 0.01},
        "deltas": [0.1],
    }
    refused = PromoteResult(
        job_id=_JOB_A,
        status="archived",
        collection=f"corpus.candidate.{_JOB_A}",
        metrics={"before": {"mean": 0.7}, "after": {"mean": 0.8}, "reason": "no_artifact_store"}
        | gate,
    )
    with _stub_pipeline(lambda *a, **kw: _TRAIN_RESULT) as mock_promote:
        mock_promote.return_value = refused
        result = await _run_finetune_job(
            job_id=_JOB_A,
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )
    assert (result["outcome"], result["reason"]) == ("archived", "no_artifact_store")
    assert {k: result[k] for k in gate} == gate  # the gate decision reaches the task output


@pytest.mark.asyncio
async def test_run_finetune_job_judges_with_the_canary_use_count_and_file_hash(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    data = _data(tmp_path)
    with _stub_pipeline(lambda *a, **kw: _TRAIN_RESULT) as mock_promote:
        await _run_finetune_job(
            job_id=_JOB_A,
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=data,
            span_logger=span_logger,
            canary_uses=6,
        )
    kwargs = mock_promote.await_args.kwargs
    assert kwargs["canary_uses"] == 6
    eval_bytes = (tmp_path / "datasets" / "eval.jsonl").read_bytes()
    assert kwargs["canary_sha256"] == hashlib.sha256(eval_bytes).hexdigest()


@pytest.mark.parametrize(
    ("task_input", "uses"),
    [
        ({"canary_uses": 6}, 6),
        ({}, None),  # an older orchestrator
        # Malformed: unknown rather than a failed job, and never a count that reads as within.
        ({"canary_uses": 6.0}, None),
        ({"canary_uses": True}, None),
        ({"canary_uses": "6"}, None),
        ({"canary_uses": 0}, None),
        ({"canary_uses": -1}, None),
    ],
)
async def test_worker_reads_canary_uses_from_the_task_input(
    tmp_path: Path, task_input: dict[str, Any], uses: int | None
) -> None:
    """The orchestrator's count reaches the job; anything but an int >= 1 is unknown."""
    handlers: dict[str, Any] = {}
    at_most_once: dict[str, bool] = {}

    def register(name: str, fn: Any, **kwargs: Any) -> None:
        handlers[name] = fn
        at_most_once[name] = kwargs.get("at_most_once", False)

    engine = MagicMock()
    engine.register_workflow.side_effect = register
    engine.run = AsyncMock()
    remote = MagicMock()
    remote.return_value.__aenter__ = AsyncMock(return_value=engine)
    remote.return_value.__aexit__ = AsyncMock(return_value=None)
    with (
        patch("helix.worker.__main__.configure_otel"),
        patch("helix.worker.__main__.signal.signal"),
        patch("helix.worker.__main__.get_redis", return_value=None),
        patch("helix.worker.__main__.BlobStore.from_env", return_value=None),
        patch("helix.worker.__main__._build_deps"),
        patch("helix.worker.__main__.require_file"),
        patch("helix.worker.__main__.RemoteEngine", remote),
        patch("helix.worker.__main__._run_finetune_job", new_callable=AsyncMock) as run_job,
    ):
        await _run(
            orchestrator="grpc://o",
            nats_url="nats://n",
            pool="research",
            qdrant_url="http://q",
            qdrant_path=None,
            collection="corpus.active",
            top_k=10,
            model=None,
            data=_data(tmp_path),
            gate=GateConfig(),
        )
        await handlers["finetune_job"](job_id=_JOB_A, train_split="t", eval_split="e", **task_input)
    assert run_job.await_args.kwargs["canary_uses"] == uses
    assert at_most_once == {"deep_research": False, "finetune_job": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setting", "claims"),
    [(None, False), ("", False), ("0", False), ("false", False), ("1", True), ("True", True)],
)
async def test_worker_claims_task_leases_only_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str | None, claims: bool
) -> None:
    """Unset keeps the worker off ClaimTask, so an orchestrator outage cannot stop a task."""
    if setting is None:
        monkeypatch.delenv("HELIX_WORKER_TASK_LEASES", raising=False)
    else:
        monkeypatch.setenv("HELIX_WORKER_TASK_LEASES", setting)
    remote = MagicMock()
    remote.return_value.__aenter__ = AsyncMock(return_value=MagicMock(run=AsyncMock()))
    remote.return_value.__aexit__ = AsyncMock(return_value=None)
    with (
        patch("helix.worker.__main__.configure_otel"),
        patch("helix.worker.__main__.signal.signal"),
        patch("helix.worker.__main__.get_redis", return_value=None),
        patch("helix.worker.__main__.BlobStore.from_env", return_value=None),
        patch("helix.worker.__main__._build_deps"),
        patch("helix.worker.__main__.require_file"),
        patch("helix.worker.__main__.RemoteEngine", remote),
    ):
        await _run(
            orchestrator="grpc://o",
            nats_url="nats://n",
            pool="research",
            qdrant_url="http://q",
            qdrant_path=None,
            collection="corpus.active",
            top_k=10,
            model=None,
            data=_data(tmp_path),
            gate=GateConfig(),
        )
    assert remote.call_args.kwargs["task_leases"] is claims


@pytest.mark.asyncio
async def test_run_finetune_job_trains_with_shared_config(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    stub = MagicMock(Checkpoint=AsyncMock())

    def _train(triplets: Any, output_dir: str, *, config: TrainConfig, **_: Any) -> TrainResult:
        assert config is DEFAULT_TRAIN_CONFIG
        payload = json.loads(stub.Checkpoint.await_args.args[0].state)
        assert payload == {"phase": "training", "config": config.to_dict()}
        return _TRAIN_RESULT

    token = _current_task.set(
        _TaskCtx(task_id="task-1", attempt=1, worker_id="worker-1", stub=stub)
    )
    try:
        with _stub_pipeline(_train):
            await _run_finetune_job(
                job_id="00000000-0000-4000-8000-000000000006",
                train_split="train",
                eval_split="eval",
                ch_http_url="http://localhost:8123",
                data=_data(tmp_path),
                span_logger=span_logger,
            )
    finally:
        _current_task.reset(token)
    assert [json.loads(c.args[0].state)["phase"] for c in stub.Checkpoint.await_args_list] == [
        "mining",
        "training",
        "evaluating",
    ]
    assert DEFAULT_TRAIN_CONFIG.batch_size == 4


def test_main_resolves_models_dir_to_absolute() -> None:
    """A relative HELIX_MODELS_DIR is resolved once at startup, not per-job against CWD."""
    with patch("helix.worker.__main__._run", new_callable=AsyncMock) as mock_run:
        result = CliRunner().invoke(main, [], env={"HELIX_MODELS_DIR": "rel/models"})

    assert result.exit_code == 0, result.output
    models_dir = mock_run.call_args.kwargs["data"].models
    assert models_dir.is_absolute() and str(models_dir).endswith("rel/models")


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
            job_id="00000000-0000-4000-8000-000000000007",
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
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


_JOB_A = "00000000-0000-4000-8000-0000000000a1"
_JOB_B = "00000000-0000-4000-8000-0000000000b2"


@pytest.mark.asyncio
async def test_run_finetune_job_wires_canary_lock_and_warmup(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    """Shared backends reach promote_candidate; models warm before the lock; prune is scoped."""
    events: list[str] = []
    index_sentinel, retrieve_sentinel = object(), object()
    redis_sentinel = object()

    @asynccontextmanager
    async def _recording_lock(alias: str, redis: Any = None) -> AsyncIterator[None]:
        events.append(f"lock:{alias}:{redis is redis_sentinel}")
        yield
        events.append("unlock")

    async def _promote(**kwargs: Any) -> PromoteResult:
        events.append("promote")
        return _PROMOTE_RESULT

    async def _prune(adapter: Any, *, alias: str) -> list[str]:
        events.append(f"prune:{alias}")
        return []

    with (
        _stub_pipeline(lambda *a, **kw: _TRAIN_RESULT) as mock_promote,
        patch(
            "helix.worker.__main__.build_promotion_backends",
            return_value=(index_sentinel, retrieve_sentinel),
        ) as mock_backends,
        patch("helix.worker.__main__.promotion_lock", _recording_lock),
        patch("helix.worker.__main__.prune_candidates", side_effect=_prune),
        patch("helix.worker.__main__._warm_models", side_effect=lambda *a: events.append("warm")),
    ):
        mock_promote.side_effect = _promote
        await _run_finetune_job(
            job_id=_JOB_A,
            train_split="train",
            eval_split="eval",
            corpus_alias="corpus.x",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            redis=redis_sentinel,  # type: ignore[arg-type]
            span_logger=span_logger,
            gate=GateConfig(alpha=0.2),
        )

    kwargs = mock_promote.await_args.kwargs
    assert kwargs["config"].gate == GateConfig(alpha=0.2)  # the worker's env-read gate
    assert kwargs["index_fn"] is index_sentinel
    assert kwargs["retrieve_fn"] is retrieve_sentinel
    assert events == ["warm", "lock:corpus.x:True", "promote", "prune:corpus.x", "unlock"]
    # The "before" arm is the serving resolver, re-reading the alias under the lock.
    base = mock_backends.call_args.kwargs["base_embedder"]
    assert isinstance(base, EmbedderResolver) and base._ttl == 0 and not base._keep_serving


@pytest.mark.asyncio
async def test_finetune_jobs_train_one_at_a_time(tmp_path: Any, span_logger: SpanLogger) -> None:
    """RemoteEngine runs acked tasks concurrently; only one ~7 GB fit may run per pod."""
    active = peak = 0
    mu = threading.Lock()

    def _train(*args: Any, **kwargs: Any) -> TrainResult:
        nonlocal active, peak
        with mu:
            active += 1
            peak = max(peak, active)
        time.sleep(0.3)
        with mu:
            active -= 1
        return _TRAIN_RESULT

    with (
        _stub_pipeline(_train),
        patch("helix.worker.__main__._TRAINING_SLOTS", asyncio.Semaphore(1)),
    ):
        await asyncio.gather(
            *(
                _run_finetune_job(
                    job_id=job,
                    train_split="train",
                    eval_split="eval",
                    ch_http_url="http://localhost:8123",
                    data=_data(tmp_path),
                    span_logger=span_logger,
                )
                for job in (_JOB_A, _JOB_B)
            )
        )
    assert peak == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("job_id", ["", "..", "../etc", "not-a-uuid"])
async def test_run_finetune_job_rejects_non_uuid_job_id(
    job_id: str, tmp_path: Any, span_logger: SpanLogger
) -> None:
    """job_id names a dir that is rmtree'd; anything but a UUID is refused before any I/O."""
    with pytest.raises(ValueError):
        await _run_finetune_job(
            job_id=job_id,
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )


_HOLDOUT = "hotpotqa_dev_holdout_500"


@pytest.mark.parametrize("name", ["Train", "train\n", "a.b", "a-b", "x_holdout_y", "..", "/abs"])
def test_split_name_rule(name: str) -> None:
    with pytest.raises(ValueError, match="invalid split"):
        split_name(name)
    assert split_name("bright_biology_train") == "bright_biology_train"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("train_split", "eval_split"),
    [
        ("../../etc/passwd", "eval"),
        ("train", "/etc/passwd"),
        ("datasets/train", "eval"),
        ("train", _HOLDOUT),
        ("", "eval"),
    ],
)
async def test_run_finetune_job_rejects_split_that_is_not_a_name(
    train_split: str,
    eval_split: str,
    tmp_path: Path,
    span_logger: SpanLogger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REST split values are names under the data root; holdout is refused even unlocked."""
    data = _data(tmp_path)
    (tmp_path / "datasets" / f"{_HOLDOUT}.jsonl").write_text(json.dumps(_EXAMPLE))
    monkeypatch.setenv("HELIX_HOLDOUT_UNLOCK", "1")
    with (
        patch("helix.worker.__main__.mine_from_clickhouse", new_callable=AsyncMock) as mock_mine,
        pytest.raises(ValueError, match="invalid split"),
    ):
        await _run_finetune_job(
            job_id=_JOB_A,
            train_split=train_split,
            eval_split=eval_split,
            ch_http_url="http://localhost:8123",
            data=data,
            span_logger=span_logger,
        )
    mock_mine.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_finetune_job_missing_split_fails_readably(
    tmp_path: Path, span_logger: SpanLogger
) -> None:
    """The error reaches the runs API: it names the setting, never the worker's host path."""
    with pytest.raises(FileNotFoundError) as exc_info:
        await _run_finetune_job(
            job_id=_JOB_A,
            train_split="nope",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )
    message = str(exc_info.value)
    assert (
        message == "dataset split 'nope' not found (expected at HELIX_DATA_DIR/datasets/nope.jsonl)"
    )
    assert str(tmp_path) not in message


def test_split_symlinked_to_a_holdout_file_is_refused(tmp_path: Path) -> None:
    """A link under datasets/ cannot smuggle a holdout file past the name rule (fake file)."""
    data = _data(tmp_path)
    fake = tmp_path / "fake_holdout_set.jsonl"
    fake.write_text(json.dumps(_EXAMPLE))
    (tmp_path / "datasets" / "innocent.jsonl").symlink_to(fake)
    with pytest.raises(ValueError, match="links to a holdout file"):
        data.split("innocent")
    assert data.split("train") == tmp_path / "datasets" / "train.jsonl"


@pytest.mark.asyncio
@pytest.mark.parametrize("promote_fails", [False, True])
async def test_canary_models_are_released_before_the_training_slot(
    promote_fails: bool, tmp_path: Any, span_logger: SpanLogger
) -> None:
    """The next ~7 GB fit is admitted on slot release: no canary model may still be alive."""
    import weakref

    import helix.cli as cli_mod

    refs: list[weakref.ref[Any]] = []
    alive_at_release: list[int] = []

    class _Model:
        def load(self) -> None:
            pass

        def embed_queries(self, texts: list[str]) -> list[list[float]]:
            return [[0.0] for _ in texts]

        def rerank(self, query: str, passages: list[str], top_k: int = 10) -> list[Any]:
            return []

    def _model(*_: Any) -> _Model:
        model = _Model()
        refs.append(weakref.ref(model))
        return model

    def _backends(*, base_embedder: Any, candidate_embedder: Any, reranker: Any, **_: Any) -> Any:
        async def _retrieve(query: str, collection: str, k: int) -> list[str]:
            return [str(id(m)) for m in (base_embedder, candidate_embedder, reranker)]

        return None, _retrieve

    async def _promote(**kwargs: Any) -> PromoteResult:
        if promote_fails:
            raise RuntimeError("canary failed")
        return _PROMOTE_RESULT

    class _CheckingSlot(asyncio.Semaphore):
        def release(self) -> None:
            alive_at_release.append(sum(ref() is not None for ref in refs))
            super().release()

    with (
        _stub_pipeline(lambda *a, **kw: _TRAIN_RESULT),
        patch.object(cli_mod, "_build_embedder", _model),
        patch.object(cli_mod, "_build_candidate_embedder", _model),
        patch.object(cli_mod, "_build_reranker", _model),
        patch("helix.worker.__main__._warm_models", new=lambda *a: None),
        patch("helix.worker.__main__.build_promotion_backends", new=_backends),
        patch("helix.worker.__main__.promote_candidate", new=_promote),
        patch("helix.worker.__main__._TRAINING_SLOTS", _CheckingSlot(1)),
    ):
        run = _run_finetune_job(
            job_id=_JOB_A,
            train_split="train",
            eval_split="eval",
            corpus_alias="corpus.release",
            ch_http_url="http://localhost:8123",
            data=_data(tmp_path),
            span_logger=span_logger,
        )
        if promote_fails:
            with pytest.raises(RuntimeError, match="canary failed"):
                await run
        else:
            await run

    assert len(refs) == 3
    assert alive_at_release == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("training_raises", [False, True])
async def test_cancel_during_training_sets_stop_flag_holds_slot_and_cleans_dir(
    tmp_path: Any, span_logger: SpanLogger, training_raises: bool
) -> None:
    """Cancelling during training sets stop_event, shields slot until thread exits, cleans dir."""
    data = _data(tmp_path)
    training_entered = threading.Event()
    allow_thread_exit = threading.Event()
    observed_stop_events: list[threading.Event] = []
    cancelled_dirs: list[Path] = []
    job_b_entered = asyncio.Event()

    def _blocking_train(
        triplets: Any, output_dir: str, *, config: Any = None, stop_event: Any = None
    ) -> TrainResult:
        if len(observed_stop_events) == 0:
            assert stop_event is not None
            observed_stop_events.append(stop_event)
            cancelled_dirs.append(Path(output_dir))
            Path(output_dir).mkdir(parents=True, exist_ok=True)
            (Path(output_dir) / "partial.bin").write_bytes(b"partial")
            training_entered.set()
            assert allow_thread_exit.wait(timeout=5)
            assert stop_event.is_set()
            if training_raises:
                raise RuntimeError("training backend stopped with an error")
            return _TRAIN_RESULT
        return _TRAIN_RESULT

    async def _run_b() -> dict[str, Any]:
        job_b_entered.set()
        return await _run_finetune_job(
            job_id=_JOB_B,
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=data,
            span_logger=span_logger,
        )

    with (
        _stub_pipeline(_blocking_train),
        patch("helix.worker.__main__._TRAINING_SLOTS", asyncio.Semaphore(1)),
    ):
        task_a = asyncio.create_task(
            _run_finetune_job(
                job_id=_JOB_A,
                train_split="train",
                eval_split="eval",
                ch_http_url="http://localhost:8123",
                data=data,
                span_logger=span_logger,
            )
        )
        assert await asyncio.to_thread(training_entered.wait, 2)

        task_b = asyncio.create_task(_run_b())
        await asyncio.sleep(0.05)

        # Repeated cancels must signal stop_event without releasing the slot early.
        task_a.cancel()
        await asyncio.sleep(0.02)
        task_a.cancel()
        await asyncio.sleep(0.05)

        assert observed_stop_events[0].is_set()
        assert not task_a.done()
        assert not task_b.done()
        # Job B is queued at _TRAINING_SLOTS (not inside _run_finetune_job's training).
        assert job_b_entered.is_set()
        assert not (tmp_path / _JOB_B).exists()

        allow_thread_exit.set()
        with pytest.raises(asyncio.CancelledError):
            await task_a
        result_b = await task_b

    assert not cancelled_dirs[0].exists()
    assert result_b["outcome"] == "promoted"


async def test_cancelled_checkpoint_is_cleaned_under_the_slot_and_isolated_from_retry(
    tmp_path: Path, span_logger: SpanLogger
) -> None:
    data = _data(tmp_path)
    slot = asyncio.Semaphore(1)
    uploading = asyncio.Event()
    paths: list[Path] = []
    cleanup_held_slot: list[bool] = []
    rmtree = shutil.rmtree

    def train(triplets: Any, output_dir: str, **_: Any) -> TrainResult:
        path = Path(output_dir)
        paths.append(path)
        path.mkdir(parents=True)
        (path / "model.bin").write_bytes(b"checkpoint")
        return _TRAIN_RESULT

    async def upload(*_: Any) -> None:
        if len(paths) == 1:
            uploading.set()
            await asyncio.Event().wait()

    def cleanup(path: str, *args: Any, **kwargs: Any) -> None:
        cleanup_held_slot.append(slot.locked())
        rmtree(path, *args, **kwargs)

    async def run() -> dict[str, Any]:
        return await _run_finetune_job(
            job_id=_JOB_A,
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=data,
            span_logger=span_logger,
        )

    with (
        _stub_pipeline(train),
        patch("helix.worker.__main__._TRAINING_SLOTS", slot),
        patch("helix.worker.__main__._upload_artifact", upload),
        patch("helix.worker.__main__.shutil.rmtree", cleanup),
    ):
        old = asyncio.create_task(run())
        try:
            await asyncio.wait_for(uploading.wait(), timeout=5)
        finally:
            old.cancel()
            with pytest.raises(asyncio.CancelledError):
                await old
        assert not paths[0].exists()
        await run()

    assert (paths[1] / "model.bin").read_bytes() == b"checkpoint"
    assert (cleanup_held_slot, paths[0] != paths[1]) == ([True], True)


@pytest.mark.asyncio
async def test_cancel_during_model_warmup_holds_slot_until_the_thread_exits(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    """Cancelling cannot stop a thread: the slot and checkpoint stay until it returns."""
    import threading

    import helix.cli as cli_mod

    warming, finish = threading.Event(), threading.Event()
    slot = asyncio.Semaphore(1)
    data = _data(tmp_path)
    trained_paths: list[Path] = []

    def _warm(*_: Any) -> None:
        warming.set()
        finish.wait(10)

    def _train(
        triplets: Any, out: str, *, config: Any = None, stop_event: Any = None
    ) -> TrainResult:
        output_dir = Path(out)
        output_dir.mkdir(parents=True, exist_ok=True)
        trained_paths.append(output_dir)
        return _TRAIN_RESULT

    class _Resolver:
        async def resolve(self) -> None:
            pass

    with (
        _stub_pipeline(_train),
        patch.object(cli_mod, "_build_resolver", lambda *a, **kw: _Resolver()),
        patch.object(cli_mod, "_build_candidate_embedder", lambda *a: object()),
        patch.object(cli_mod, "_build_reranker", lambda: object()),
        patch("helix.worker.__main__._warm_models", new=_warm),
        patch("helix.worker.__main__._TRAINING_SLOTS", slot),
    ):
        task = asyncio.create_task(
            _run_finetune_job(
                job_id=_JOB_A,
                train_split="train",
                eval_split="eval",
                ch_http_url="http://localhost:8123",
                data=data,
                span_logger=span_logger,
            )
        )
        try:
            assert await asyncio.to_thread(warming.wait, 10)
            (output_dir,) = trained_paths
            for _ in range(2):  # a repeated cancel must not break the wait either
                task.cancel()
                await asyncio.sleep(0.05)
                assert not task.done()
                assert slot.locked()
                assert output_dir.is_dir()
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert not slot.locked()
    assert not output_dir.exists()


@pytest.mark.asyncio
async def test_cancel_at_evaluating_before_gate_leaves_alias_unchanged(
    tmp_path: Any, span_logger: SpanLogger
) -> None:
    """Cancelling while evaluating before set_alias leaves the Qdrant alias untouched."""
    from test_remote_engine_ack import Harness

    from helix.runtime import remote_engine
    from helix.v1 import orchestrator_pb2

    data = _data(tmp_path)
    trained_paths: list[Path] = []
    eval_started = asyncio.Event()
    swapped: list[tuple[str, str]] = []

    class _Adapter:
        def __init__(self, *, collection_alias: str = "corpus.active", **_: Any) -> None:
            self.alias = collection_alias

        async def __aenter__(self) -> _Adapter:
            return self

        async def __aexit__(self, *_: Any) -> None:
            pass

        async def alias_target(self, alias: str) -> str:
            return "corpus.base"

        async def first_payload(self, collection: str) -> None:
            return None

        async def set_alias(self, alias: str, collection: str) -> None:
            swapped.append((alias, collection))

    async def _slow_promote(**kwargs: Any) -> PromoteResult:
        eval_started.set()
        await asyncio.Event().wait()
        return _PROMOTE_RESULT

    def _train(
        triplets: Any, output_dir: str, *, config: Any = None, stop_event: Any = None
    ) -> TrainResult:
        path = Path(output_dir)
        path.mkdir(parents=True, exist_ok=True)
        (path / "weights.bin").write_bytes(b"ok")
        trained_paths.append(path)
        return _TRAIN_RESULT

    async def _handler(**kw: Any) -> dict[str, Any]:
        return await _run_finetune_job(
            job_id=_JOB_A,
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=data,
            span_logger=span_logger,
        )

    h = Harness(task_leases=True, heartbeat_interval_s=0.01)
    h.engine.register_workflow("finetune_job", _handler, at_most_once=True)
    h.stub.lease_disposition = "granted"

    async def _hb(
        requests: Any,
    ) -> AsyncIterator[orchestrator_pb2.HeartbeatResponse]:
        async for req in requests:
            if eval_started.is_set() and req.in_flight_tasks:
                yield orchestrator_pb2.HeartbeatResponse(cancel_tasks=list(req.in_flight_tasks))
            else:
                yield orchestrator_pb2.HeartbeatResponse()

    async def _complete(
        request: orchestrator_pb2.CompleteTaskRequest, **_: Any
    ) -> orchestrator_pb2.CompleteTaskResponse:
        h.events.append("reported")
        h.stub.results.append(request.result)
        return orchestrator_pb2.CompleteTaskResponse(disposition="superseded")

    h.stub.Heartbeat = _hb  # type: ignore[method-assign]
    h.stub.CompleteTask = _complete  # type: ignore[method-assign]

    from helix.v1 import types_pb2

    msg = h.msg(workflow="finetune_job")
    env = types_pb2.TaskEnvelope(
        task_id="task-1",
        run_id="run-1",
        workflow_name="finetune_job",
        attempt_number=1,
        input_json=b"{}",
    )
    msg.data = env.SerializeToString()

    with (
        _stub_pipeline(_train),
        patch("helix.worker.__main__.QdrantAdapter", _Adapter),
        patch("helix.worker.__main__.promote_candidate", side_effect=_slow_promote),
        patch.object(remote_engine, "_HEARTBEAT_RECONNECT_S", 0),
    ):
        h.engine._running = True
        hb_task = asyncio.create_task(h.engine._heartbeat_loop())
        try:
            await asyncio.wait_for(h.engine._process(msg), timeout=3)
        finally:
            h.engine._running = False
            hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)

    assert swapped == []
    (output_dir,) = trained_paths
    assert not output_dir.exists()
    assert h.stub.results[0].status == "cancelled"
    assert h.events == ["reported", "ack"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lease", "heartbeat", "should_swap"),
    [
        ("off", "cancelled", False),
        ("unimplemented", "cancelled", False),
        ("granted", "cancelled", False),
        ("off", "error", False),
        ("off", "no_response", False),
        ("off", "legacy", True),
        ("off", "flaky", True),
        ("granted", "legacy", True),
        ("superseded", "legacy", False),
    ],
)
async def test_pre_swap_checks_task_liveness_through_promote_job(
    tmp_path: Any, span_logger: SpanLogger, lease: str, heartbeat: str, should_swap: bool
) -> None:
    """Exercise the last liveness gate with the real promotion flow."""
    from test_remote_engine_ack import Harness

    from helix.v1 import orchestrator_pb2, types_pb2

    data = _data(tmp_path)
    (tmp_path / "datasets" / "eval.jsonl").write_text("\n".join([json.dumps(_EXAMPLE)] * 2) + "\n")
    swapped: list[tuple[str, str]] = []
    indexed: list[str] = []
    checked: list[orchestrator_pb2.HeartbeatRequest] = []

    class _Adapter:
        def __init__(self, *, collection_alias: str = "corpus.active", **_: Any) -> None:
            self.alias = collection_alias

        async def __aenter__(self) -> _Adapter:
            return self

        async def __aexit__(self, *_: Any) -> None:
            pass

        async def alias_target(self, alias: str) -> str:
            return "corpus.base"

        async def first_payload(self, collection: str) -> None:
            return None

        async def set_alias(self, alias: str, collection: str) -> None:
            swapped.append((alias, collection))

    async def _index(corpus: str, collection: str) -> None:
        indexed.append(collection)

    async def _retrieve(query: str, collection: str, k: int) -> list[str]:
        return ["doc-wash"] if collection in indexed else ["wrong"]

    def _train(
        triplets: Any, output_dir: str, *, config: Any = None, stop_event: Any = None
    ) -> TrainResult:
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        return _TRAIN_RESULT

    async def _handler(**kw: Any) -> dict[str, Any]:
        return await _run_finetune_job(
            job_id=_JOB_A,
            train_split="train",
            eval_split="eval",
            ch_http_url="http://localhost:8123",
            data=data,
            span_logger=span_logger,
            gate=GateConfig(min_n=1, min_effect=0.0, alpha=0.99),
        )

    h = Harness(
        task_leases=lease != "off",
        claim_retry_delays=(0.0,) if heartbeat == "flaky" else (),
    )
    h.engine.register_workflow("finetune_job", _handler, at_most_once=True)

    async def _claim(
        request: orchestrator_pb2.ClaimTaskRequest, **_: Any
    ) -> orchestrator_pb2.ClaimTaskResponse:
        h.stub.claims.append(request)
        if lease == "unimplemented":
            raise grpc.aio.AioRpcError(
                grpc.StatusCode.UNIMPLEMENTED, grpc.aio.Metadata(), grpc.aio.Metadata()
            )
        disposition = "granted" if len(h.stub.claims) == 1 else lease
        return orchestrator_pb2.ClaimTaskResponse(disposition=disposition, lease_seconds=30)

    async def _heartbeat(
        requests: AsyncIterator[orchestrator_pb2.HeartbeatRequest], **_: Any
    ) -> AsyncIterator[orchestrator_pb2.HeartbeatResponse]:
        async for request in requests:
            checked.append(request)
            if heartbeat == "error" or (heartbeat == "flaky" and len(checked) == 1):
                raise grpc.aio.AioRpcError(
                    grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata()
                )
            if heartbeat == "no_response":
                return
            yield orchestrator_pb2.HeartbeatResponse(
                cancel_tasks=request.in_flight_tasks if heartbeat == "cancelled" else []
            )

    h.stub.ClaimTask = _claim  # type: ignore[method-assign]
    h.stub.Heartbeat = _heartbeat  # type: ignore[method-assign]
    msg = h.msg(workflow="finetune_job")
    msg.data = types_pb2.TaskEnvelope(
        task_id="task-1",
        run_id="run-1",
        workflow_name="finetune_job",
        attempt_number=1,
        input_json=b"{}",
    ).SerializeToString()

    with (
        patch("helix.worker.__main__.mine_from_clickhouse", AsyncMock(return_value=[_CASE])),
        patch("helix.worker.__main__.build_triplets", return_value=[_TRIPLET]),
        patch("helix.worker.__main__.train_embedding", side_effect=_train),
        patch("helix.worker.__main__.QdrantAdapter", _Adapter),
        patch("helix.cli._build_embedder", return_value=MagicMock()),
        patch("helix.cli._build_candidate_embedder", return_value=MagicMock()),
        patch("helix.cli._build_reranker", return_value=MagicMock()),
        patch("helix.worker.__main__._warm_models"),
        patch("helix.worker.__main__.build_promotion_backends", return_value=(_index, _retrieve)),
        patch("helix.worker.__main__.prune_candidates", new_callable=AsyncMock),
        patch("helix.worker.__main__._upload_artifact", AsyncMock(return_value="s3://b/a.tar.gz")),
    ):
        await h.engine._process(msg)

    assert len(indexed) == 1
    assert swapped == ([("corpus.active", indexed[0])] if should_swap else [])
    if lease == "superseded":
        assert len(h.stub.claims) == 2
        assert not checked
    else:
        assert len(checked) == (2 if heartbeat == "flaky" else 1)
        request = checked[-1]
        assert request.worker_id == "worker-1"
        assert [(ref.task_id, ref.attempt_number) for ref in request.in_flight_tasks] == [
            ("task-1", 1)
        ]
    if should_swap:
        assert h.stub.results[0].status == "succeeded"
        assert json.loads(h.stub.results[0].output_json)["outcome"] == "promoted"
    elif heartbeat in {"error", "no_response"}:
        assert h.stub.results[0].status == "failed"
        assert h.stub.results[0].error == "pre-swap heartbeat could not confirm task liveness"
    else:
        assert json.loads(h.stub.results[0].output_json)["reason"] == "cancelled"
