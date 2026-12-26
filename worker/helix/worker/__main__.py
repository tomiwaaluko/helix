"""Python worker entrypoint for remote (M1) mode.

Usage:
    python -m helix.worker \\
      --orchestrator grpc://localhost:50051 \\
      --nats nats://localhost:4222 \\
      --pool deep_research

The worker registers with the Go orchestrator, subscribes to NATS for task
envelopes, executes the deep_research workflow in local mode (no current_engine),
and reports completion via gRPC CompleteTask.
"""

from __future__ import annotations

import asyncio
import gc
import io
import logging
import os
import shutil
import signal
import sys
import tarfile
import threading
import traceback
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from helix import configure_redis
from helix.eval.corpus import load_corpus
from helix.eval.harness import load_dataset
from helix.logging import SpanLogger
from helix.otel import configure_otel
from helix.rag.miner.miner import FailureCase, mine_from_clickhouse
from helix.rag.promotion.backends import build_promotion_backends
from helix.rag.promotion.lock import promotion_lock
from helix.rag.promotion.promote import (
    DEFAULT_GATE_CONFIG,
    GateConfig,
    PromoteConfig,
    PromoteResult,
    candidate_collection,
    file_sha256,
    promote_candidate,
    prune_candidates,
)
from helix.rag.retriever import HybridRetriever
from helix.rag.trainer.train import DEFAULT_TRAIN_CONFIG, TrainResult, train_embedding
from helix.rag.trainer.triplets import build_triplets
from helix.runtime.remote_engine import RemoteEngine, _current_task, emit_task_checkpoint
from helix.runtime.threads import to_thread_to_completion
from helix.tools.blob import BlobStore, BlobStoreConfigError
from helix.tools.bm25 import BM25Index
from helix.tools.llm_cache import LLMCache
from helix.tools.qdrant_adapter import QdrantAdapter
from helix.tools.rate_limit import RedisRateLimiter
from helix.tools.redis_conn import get_redis
from helix.worker.data import DEFAULT_DATA_DIR, DataPaths, require_file
from helix.workflows.deep_research import ResearchDeps, deep_research, using_research_deps

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from helix.tools.embedder import Embedder
    from helix.tools.reranker import Reranker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
logger = logging.getLogger("helix.worker")

# One fit (~7 GB peak) per pod: RemoteEngine starts every acked task at once, so training
# and the candidate corpus embed are capped here (the finetune pool limit is 8Gi).
_TRAINING_SLOTS = asyncio.Semaphore(1)


def _build_deps(
    *,
    qdrant_url: str,
    qdrant_path: str | None,
    bm25_path: Path,
    collection_alias: str,
    top_k: int,
    model: str | None,
    span_logger: SpanLogger,
    models_dir: Path,
    rate_limiter: RedisRateLimiter | None = None,
    blob_store: BlobStore | None = None,
) -> ResearchDeps:
    # Import here to avoid heavy init at module load
    from helix.cli import (
        _build_adapter,
        _build_completion_fns,
        _build_reranker,
        _build_resolver,
    )

    bm25 = BM25Index.load(bm25_path)
    adapter = _build_adapter(
        span_logger,
        url=qdrant_url,
        path=qdrant_path,
        collection_alias=collection_alias,
    )
    # Queries follow the alias: within the resolver TTL of a promotion, the candidate embedder.
    # Serving only: a failed load of a new target keeps answering with the current pair.
    resolver = _build_resolver(
        adapter, span_logger, models_dir=models_dir, blob_store=blob_store, keep_serving=True
    )
    retriever = HybridRetriever(resolver, adapter, bm25, _build_reranker(), span_logger=span_logger)
    completion_fn, cost_fn = _build_completion_fns()
    return ResearchDeps(
        retriever=retriever,
        top_k=top_k,
        model=model,
        span_logger=span_logger,
        cache=LLMCache(),
        completion_fn=completion_fn,
        cost_fn=cost_fn,
        rate_limiter=rate_limiter,
        blob_store=blob_store,
    )


def _tar_dir(output_dir: str) -> bytes | None:
    """Tar+gzip a directory to bytes (blocking; run via ``asyncio.to_thread``).

    Returns ``None`` when the directory does not exist.
    """
    if not Path(output_dir).is_dir():
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(output_dir, arcname=Path(output_dir).name)
    return buf.getvalue()


async def _upload_artifact(output_dir: str, job_id: str) -> str | None:
    """Tar a trained checkpoint directory and upload it to MinIO.

    Returns the ``s3://`` artifact URI, or ``None`` when MinIO is unconfigured
    (``S3_ENDPOINT`` unset) or the checkpoint directory does not exist; promotion
    then archives instead of swapping, since serving could not load the model. The filesystem-bound
    tarring runs in a worker thread to avoid blocking the event loop.
    """
    blob_store = BlobStore.from_env()
    if blob_store is None:
        return None

    data = await to_thread_to_completion(_tar_dir, output_dir)
    if data is None:
        return None

    uri = await blob_store.put_artifact(data, Path(output_dir).name)
    logger.info("finetune_job %s: uploaded checkpoint → %s", job_id, uri)
    return uri


def _warm_models(embedders: tuple[Embedder, ...], reranker: Reranker) -> None:
    """Force the lazy model loads (blocking; run via ``to_thread_to_completion``)."""
    for embedder in embedders:
        embedder.embed_queries(["warmup"])
    reranker.rerank("warmup", ["warmup"])


async def _promote_job(
    *,
    job_id: str,
    output_dir: str,
    eval_path: Path,
    corpus_path: Path,
    corpus_alias: str,
    bm25_path: Path,
    models_dir: Path,
    checkpoint_uri: str | None,
    redis: Redis | None,
    span_logger: SpanLogger,
    gate: GateConfig,
    canary_uses: int | None = None,
) -> PromoteResult:
    """Canary-evaluate and maybe promote. The canary models live only in this frame."""
    from helix.cli import _build_candidate_embedder, _build_reranker, _build_resolver

    qdrant_url = os.environ.get("QDRANT_URL", "http://localhost:6333")
    eval_examples, eval_sha256 = await asyncio.to_thread(
        lambda: (load_dataset(eval_path), file_sha256(eval_path))
    )
    adapter = QdrantAdapter(url=qdrant_url, collection_alias=corpus_alias, span_logger=span_logger)
    async with adapter:
        # The "before" arm is what serving gets: the alias target's own embedder. TTL 0, so
        # under the lock it reads the alias as it stands, not as it was before the wait; strict
        # (no keep_serving), so a target that fails to load fails the job instead of measuring a
        # superseded model.
        base_embedder = _build_resolver(adapter, span_logger, models_dir=models_dir, ttl_s=0)
        candidate_embedder = _build_candidate_embedder(output_dir, span_logger)
        reranker = _build_reranker()
        # Cold model loads take tens of seconds: do them off the loop and before the lock,
        # so neither heartbeats nor the Redis lease stall while the lock is held.
        await base_embedder.resolve()
        await to_thread_to_completion(_warm_models, (candidate_embedder,), reranker)
        collection = candidate_collection(Path(output_dir).name)
        index_fn, retrieve_fn = build_promotion_backends(
            base_embedder=base_embedder,
            candidate_embedder=candidate_embedder,
            reranker=reranker,
            adapter=adapter,
            candidate_collection=collection,
            bm25_path=str(bm25_path),
            span_logger=span_logger,
        )
        async with promotion_lock(corpus_alias, redis):
            task_ctx = _current_task.get()
            result = await promote_candidate(
                checkpoint_dir=output_dir,
                corpus_path=str(corpus_path),
                examples=eval_examples,
                job_id=job_id,
                checkpoint_uri=checkpoint_uri,
                adapter=adapter,
                config=PromoteConfig(gate=gate),
                index_fn=index_fn,
                retrieve_fn=retrieve_fn,
                active_alias=corpus_alias,
                canary_uses=canary_uses,
                canary_sha256=eval_sha256,
                before_promote=task_ctx.can_promote if task_ctx is not None else None,
                collection=collection,
            )
            try:
                await prune_candidates(adapter, alias=corpus_alias)
            except Exception:  # cleanup must not fail a job whose promotion already landed
                logger.exception("finetune_job %s: pruning candidate collections failed", job_id)
    return result


def _canary_uses(raw: object) -> int | None:
    """The orchestrator's count; anything but an int >= 1 is unknown, never "within budget"."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    if raw is not None:
        logger.warning("finetune_job: ignoring malformed canary_uses %r (recorded as unknown)", raw)
    return None


def _release_models() -> None:
    """Free the canary models (GBs) before the next training is admitted."""
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()


async def _run_finetune_job(
    *,
    job_id: str,
    train_split: str,
    eval_split: str,
    corpus_alias: str = "corpus.active",
    ch_http_url: str | None = None,
    mine_window_days: int = 14,
    data: DataPaths,
    redis: Redis | None = None,
    span_logger: SpanLogger,
    gate: GateConfig = DEFAULT_GATE_CONFIG,
    canary_uses: int | None = None,
) -> dict[str, Any]:
    """Run the mine → train → promote pipeline for a production finetune job.

    Returns a dict compatible with FinetuneTaskOutput (Go store) so the gRPC
    CompleteTask hook can update finetune_jobs in Postgres. ``canary_uses`` is the
    orchestrator's count of jobs on ``eval_split`` (this one included); ``None`` from an
    orchestrator that predates it.
    """
    # job_id is task input and names the dir rmtree'd below: only a UUID may reach a path.
    job_id = str(uuid.UUID(job_id))
    # Even duplicate deliveries of one attempt must use separate checkpoints and vectors.
    output_dir = str(data.models / f"{job_id}.{uuid.uuid4().hex}")
    # Splits are REST-supplied names: validate both (and find the files) before hours of work.
    train_path, eval_path = data.split(train_split), data.split(eval_split)
    corpus_path = require_file(
        data.corpus, "corpus", "HELIX_CORPUS_PATH or HELIX_DATA_DIR/corpus.jsonl"
    )

    if not ch_http_url:
        raise RuntimeError("CLICKHOUSE_HTTP_URL must be set for production finetune jobs")
    if mine_window_days <= 0:
        raise ValueError(f"mine_window_days must be positive, got {mine_window_days}")

    # Phase 1: mine the labelled train questions' failures from ClickHouse.
    train_examples, corpus = await asyncio.to_thread(
        lambda: (load_dataset(train_path), load_corpus(corpus_path))
    )
    await emit_task_checkpoint("mining")
    cases: list[FailureCase] = await mine_from_clickhouse(
        train_dataset=train_examples,
        corpus=corpus,
        ch_http_url=ch_http_url,
        max_hard_negatives=DEFAULT_TRAIN_CONFIG.negatives_per_query,
        window_days=mine_window_days,
    )
    if not cases:
        logger.info("finetune_job %s: no failures mined — archived", job_id)
        return {
            "job_id": job_id,
            "outcome": "no_failures",
            "before_recall": 0.0,
            "after_recall": 0.0,
            "failures": 0,
            "triplets": 0,
        }

    # Phase 2: build triplets and train.
    triplets = build_triplets(
        cases, corpus, negatives_per_query=DEFAULT_TRAIN_CONFIG.negatives_per_query
    )
    del corpus, train_examples  # not needed past here; the canary re-reads the corpus file
    if not triplets:
        logger.info("finetune_job %s: no triplets — archived", job_id)
        return {
            "job_id": job_id,
            "outcome": "no_triplets",
            "before_recall": 0.0,
            "after_recall": 0.0,
            "failures": len(cases),
            "triplets": 0,
        }

    await emit_task_checkpoint("training", config=DEFAULT_TRAIN_CONFIG.to_dict())
    stop_training = threading.Event()
    async with _TRAINING_SLOTS:
        cleanup_checkpoint = False
        try:
            # Training runs for minutes to hours; off the event loop so heartbeats keep flowing.
            # Shield the training future so repeated cancellations cannot release the slot before
            # the training thread has actually exited.
            train_fut = asyncio.create_task(
                asyncio.to_thread(
                    train_embedding,
                    triplets,
                    output_dir,
                    config=DEFAULT_TRAIN_CONFIG,
                    stop_event=stop_training,
                )
            )
            try:
                train_result: TrainResult = await asyncio.shield(train_fut)
            except asyncio.CancelledError:
                stop_training.set()
                while not train_fut.done():
                    try:
                        await asyncio.wait({train_fut})
                    except asyncio.CancelledError:
                        pass
                if not train_fut.cancelled():
                    train_fut.exception()  # keep the cancellation if the training backend raised
                _release_models()
                raise
            logger.info(
                "finetune_job %s: trained %d triplets → %s",
                job_id,
                train_result.triplets_count,
                output_dir,
            )

            # Upload before the canary: a promoted candidate must be loadable by every research
            # worker, so without an artifact store (S3 unset) promote_candidate refuses the swap.
            artifact_uri = await _upload_artifact(output_dir, job_id)
            cleanup_checkpoint = artifact_uri is not None

            # Phase 3: promote with the same hybrid canary as `helix finetune`.
            # The promotion outcome is returned; Postgres finetune_jobs is updated by
            # the orchestrator's CompleteTask hook, not from here.
            await emit_task_checkpoint("evaluating")
            try:
                promote_result = await _promote_job(
                    job_id=job_id,
                    output_dir=output_dir,
                    eval_path=eval_path,
                    corpus_path=corpus_path,
                    corpus_alias=corpus_alias,
                    bm25_path=data.bm25,
                    models_dir=data.models,
                    checkpoint_uri=artifact_uri,
                    redis=redis,
                    span_logger=span_logger,
                    gate=gate,
                    canary_uses=canary_uses,
                )
            except BaseException as exc:
                # The traceback pins _promote_job's frame and with it the canary models.
                traceback.clear_frames(exc.__traceback__)
                raise
            finally:
                _release_models()
        except asyncio.CancelledError:
            cleanup_checkpoint = True
            raise
        finally:
            if cleanup_checkpoint:
                await to_thread_to_completion(shutil.rmtree, output_dir, ignore_errors=True)

    before = promote_result.metrics.get("before", {}).get("mean", 0.0)
    after = promote_result.metrics.get("after", {}).get("mean", 0.0)
    logger.info(
        "finetune_job %s: %s (before=%.4f after=%.4f)",
        job_id,
        promote_result.status,
        before,
        after,
    )

    result: dict[str, Any] = {
        "job_id": job_id,
        "outcome": promote_result.status,
        "before_recall": before,
        "after_recall": after,
        "failures": len(cases),
        "triplets": train_result.triplets_count,
        "config": train_result.config.to_dict(),
    }
    if artifact_uri is not None:
        result["artifact_uri"] = artifact_uri
    for key in ("reason", "gate", "paired", "deltas"):  # why it promoted or archived
        if key in promote_result.metrics:
            result[key] = promote_result.metrics[key]
    return result


@click.command()
@click.option(
    "--orchestrator",
    default="grpc://localhost:50051",
    envvar="HELIX_ORCHESTRATOR_GRPC_URL",
    help="Go orchestrator gRPC URL",
)
@click.option(
    "--nats", "nats_url", default="nats://localhost:4222", envvar="NATS_URL", help="NATS URL"
)
@click.option(
    "--pool",
    default="deep_research",
    help="Worker pool; REST runs go to the pool named after their workflow",
)
@click.option("--qdrant-url", default="http://localhost:6333", envvar="QDRANT_URL")
@click.option("--qdrant-path", default=None, envvar="QDRANT_PATH")
@click.option(
    "--data-dir",
    default=str(DEFAULT_DATA_DIR),
    envvar="HELIX_DATA_DIR",
    help="Root for the BM25 index, corpus, datasets/<split>.jsonl and models",
)
@click.option("--bm25", "bm25_path", default=None, envvar="BM25_PATH")
@click.option("--corpus", "corpus_path", default=None, envvar="HELIX_CORPUS_PATH")
@click.option("--collection", default="corpus.active", envvar="HELIX_COLLECTION")
@click.option("--top-k", default=10, type=int, envvar="HELIX_TOP_K")
@click.option("--model", default=None, envvar="HELIX_DEFAULT_MODEL")
@click.option("--models-dir", default=None, envvar="HELIX_MODELS_DIR")
@click.option(
    "--grpc-tls-ca-file",
    default=None,
    envvar="HELIX_GRPC_TLS_CA_FILE",
    help="CA bundle for a grpcs:// orchestrator (default: system roots)",
)
def main(
    orchestrator: str,
    nats_url: str,
    pool: str,
    qdrant_url: str,
    qdrant_path: str | None,
    data_dir: str,
    bm25_path: str | None,
    corpus_path: str | None,
    collection: str,
    top_k: int,
    model: str | None,
    models_dir: str | None,
    grpc_tls_ca_file: str | None,
) -> None:
    # Resolved once here, so neither a relative variable nor a later CWD moves them.
    data = DataPaths.resolve(data_dir, bm25=bm25_path, corpus=corpus_path, models=models_dir)
    try:
        gate = GateConfig.from_env()  # a bad value fails here, not after hours of training
    except ValueError as exc:
        raise click.ClickException(f"promotion gate: {exc}") from exc
    try:
        asyncio.run(
            _run(
                orchestrator=orchestrator,
                nats_url=nats_url,
                pool=pool,
                qdrant_url=qdrant_url,
                qdrant_path=qdrant_path,
                collection=collection,
                top_k=top_k,
                model=model,
                data=data,
                gate=gate,
                grpc_tls_ca_file=grpc_tls_ca_file,
            )
        )
    except (FileNotFoundError, BlobStoreConfigError) as exc:  # startup misconfig: one line
        raise click.ClickException(str(exc)) from exc


async def _run(
    *,
    orchestrator: str,
    nats_url: str,
    pool: str,
    qdrant_url: str,
    qdrant_path: str | None,
    collection: str,
    top_k: int,
    model: str | None,
    data: DataPaths,
    gate: GateConfig,
    grpc_tls_ca_file: str | None = None,
) -> None:
    span_logger = SpanLogger()
    # No-op when unset; export failures (collector down) are dropped off the event loop.
    configure_otel(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))
    # SIGTERM takes the Ctrl-C path: the engine drains and the exit hook flushes spans.
    signal.signal(signal.SIGTERM, signal.default_int_handler)

    # M3 infra: Redis (exactly-once + rate limit) and MinIO (blob offload).
    # All three are no-ops when their env vars are unset.
    redis = get_redis(os.environ.get("REDIS_URL"))
    configure_redis(redis)  # powers helix.exactly_once for workflow authors

    blob_store = BlobStore.from_env()
    if blob_store is not None:
        await blob_store.ensure_buckets()
        logger.info("blob store ready")

    rpm = int(os.environ.get("HELIX_LLM_RPM", "0"))
    rate_limiter = RedisRateLimiter(redis, key=model or "default", rate=rpm) if rpm > 0 else None

    logger.info("building research deps ...")
    deps = _build_deps(
        qdrant_url=qdrant_url,
        qdrant_path=qdrant_path,
        bm25_path=require_file(
            data.bm25, "BM25 index", "BM25_PATH or HELIX_DATA_DIR/bright_bm25_index.pkl"
        ),
        collection_alias=collection,
        top_k=top_k,
        model=model,
        span_logger=span_logger,
        models_dir=data.models,
        rate_limiter=rate_limiter,
        blob_store=blob_store,
    )
    logger.info("deps ready")

    async def handle_deep_research(**kwargs: object) -> object:
        with using_research_deps(deps):
            return await deep_research(**kwargs)  # type: ignore[arg-type]

    ch_http_url = os.environ.get("CLICKHOUSE_HTTP_URL")

    async def handle_finetune_job(**kwargs: object) -> object:
        kw = dict(kwargs)
        return await _run_finetune_job(
            job_id=str(kw.get("job_id", "")),
            train_split=str(kw.get("train_split", "")),
            eval_split=str(kw.get("eval_split", "")),
            corpus_alias=str(kw.get("corpus_alias", "corpus.active")),
            ch_http_url=ch_http_url,
            mine_window_days=int(str(kw.get("mine_window_days", 14))),
            data=data,
            redis=redis,
            span_logger=span_logger,
            gate=gate,
            canary_uses=_canary_uses(kw.get("canary_uses")),
        )

    async with RemoteEngine(
        orchestrator_url=orchestrator,
        nats_url=nats_url,
        pool=pool,
        redis=redis,
        # Env only: a CLI flag would expose the token in the process list.
        grpc_token=os.environ.get("HELIX_GRPC_TOKEN"),
        tls_ca_file=grpc_tls_ca_file,
        ack_wait_s=float(os.environ.get("HELIX_NATS_ACK_WAIT_S", "30")),
        max_deliver=int(os.environ.get("HELIX_NATS_MAX_DELIVER", "5")),
        # Opt-in: a worker that claims cannot start a task while the orchestrator is down.
        task_leases=os.environ.get("HELIX_WORKER_TASK_LEASES", "").lower() in ("1", "true", "yes"),
    ) as engine:
        engine.register_workflow("deep_research", handle_deep_research)
        engine.register_workflow("finetune_job", handle_finetune_job, at_most_once=True)
        logger.info("worker ready — consuming from pool %s", pool)
        await engine.run()


if __name__ == "__main__":
    main()
