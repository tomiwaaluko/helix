"""Remote engine — connects a Python worker to the Go orchestrator.

The worker subscribes to NATS for TaskEnvelopes, executes the workflow handler
in local mode (no current_engine set), and reports completion via gRPC
CompleteTask. The Go orchestrator owns all state; this process owns execution.

Usage (via ``make worker`` / ``python -m helix.worker``):

    async with RemoteEngine(
        orchestrator_url="grpc://localhost:50051",
        nats_url="nats://localhost:4222",
        pool="research",
    ) as engine:
        engine.register_workflow("deep_research", deep_research_handler)
        await engine.run()
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
import uuid
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import grpc
import nats
import nats.js
import nats.js.errors

from helix.logging import SpanLogger
from helix.otel import OtelSpanExporter
from helix.runtime.context import TaskMeta, current_task_meta
from helix.runtime.idempotency import Idempotency

if TYPE_CHECKING:
    from redis.asyncio import Redis

# Proto stubs live in helix/v1/ — generated, do not edit by hand.
from helix.v1 import orchestrator_pb2, orchestrator_pb2_grpc, types_pb2

logger = logging.getLogger(__name__)

WorkflowHandler = Callable[..., Coroutine[Any, Any, Any]]


@dataclass
class _TaskCtx:
    task_id: str
    attempt: int
    stub: orchestrator_pb2_grpc.OrchestratorStub


_current_task: ContextVar[_TaskCtx | None] = ContextVar("_current_task", default=None)


async def emit_task_checkpoint(phase: str) -> None:
    """Emit a phase-progress checkpoint from inside a running workflow handler.

    Calls the gRPC Checkpoint RPC with ``{"phase": phase}`` as state.  The
    orchestrator's Checkpoint handler may use this to update intermediate
    embedding-job statuses.  No-op (and never raises) when called outside a
    remote-engine task context.
    """
    ctx = _current_task.get()
    if ctx is None:
        return
    try:
        await ctx.stub.Checkpoint(
            orchestrator_pb2.CheckpointRequest(
                task_id=ctx.task_id,
                attempt_number=ctx.attempt,
                state=json.dumps({"phase": phase}).encode(),
            )
        )
    except Exception:  # noqa: BLE001
        logger.debug("emit_task_checkpoint: gRPC call failed (non-fatal)", exc_info=True)


def _with_bearer(details: grpc.aio.ClientCallDetails, token: str) -> grpc.aio.ClientCallDetails:
    metadata = grpc.aio.Metadata(*(details.metadata or ()), ("authorization", f"Bearer {token}"))
    return details._replace(metadata=metadata)


class _UnaryAuth(grpc.aio.UnaryUnaryClientInterceptor):
    def __init__(self, token: str) -> None:
        self._token = token

    async def intercept_unary_unary(
        self,
        continuation: Callable[..., Any],
        client_call_details: grpc.aio.ClientCallDetails,
        request: Any,
    ) -> Any:
        return await continuation(_with_bearer(client_call_details, self._token), request)


# grpc.aio files an interceptor under one call type only, hence two classes.
class _StreamAuth(grpc.aio.StreamStreamClientInterceptor):
    def __init__(self, token: str) -> None:
        self._token = token

    async def intercept_stream_stream(
        self,
        continuation: Callable[..., Any],
        client_call_details: grpc.aio.ClientCallDetails,
        request_iterator: Any,
    ) -> Any:
        return await continuation(_with_bearer(client_call_details, self._token), request_iterator)


def _is_loopback(target: str) -> bool:
    host = urlsplit(f"//{target}").hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _build_channel(
    orchestrator_url: str, token: str | None, tls_ca_file: str | None
) -> grpc.aio.Channel:
    """Open the orchestrator channel: TLS for grpcs://, bearer metadata when a token is set."""
    secure = orchestrator_url.startswith("grpcs://")
    target = orchestrator_url.removeprefix("grpc://").removeprefix("grpcs://")
    if tls_ca_file and not secure:
        raise ValueError("HELIX_GRPC_TLS_CA_FILE requires a grpcs:// orchestrator URL")
    if not token and not _is_loopback(target):
        raise ValueError("HELIX_GRPC_TOKEN is required when the orchestrator is not on loopback")
    interceptors = [_UnaryAuth(token), _StreamAuth(token)] if token else []
    if not secure:
        return grpc.aio.insecure_channel(target, interceptors=interceptors)
    roots = Path(tls_ca_file).read_bytes() if tls_ca_file else None
    return grpc.aio.secure_channel(
        target,
        grpc.ssl_channel_credentials(root_certificates=roots),
        interceptors=interceptors,
    )


class RemoteEngine:
    """Manages the gRPC + NATS worker lifecycle."""

    def __init__(
        self,
        *,
        orchestrator_url: str,
        nats_url: str,
        pool: str,
        redis: Redis | None = None,
        grpc_token: str | None = None,
        tls_ca_file: str | None = None,
    ) -> None:
        self._orchestrator_url = orchestrator_url
        self._grpc_token = grpc_token
        self._tls_ca_file = tls_ca_file
        self._nats_url = nats_url
        self._pool = pool
        self._workflows: dict[str, WorkflowHandler] = {}
        self._worker_id: str = ""
        self._channel: grpc.aio.Channel | None = None
        self._stub: orchestrator_pb2_grpc.OrchestratorStub | None = None
        self._nc: nats.NATS | None = None
        self._js: nats.js.JetStreamContext | None = None
        self._span_logger = SpanLogger()
        # Exactly-once sentinel; a no-op when redis is None (M2 behavior).
        self._idempotency = Idempotency(redis)
        self._running = False

    def register_workflow(self, name: str, handler: WorkflowHandler) -> None:
        self._workflows[name] = handler

    async def __aenter__(self) -> RemoteEngine:
        await self._connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self._disconnect()

    async def _connect(self) -> None:
        self._channel = _build_channel(self._orchestrator_url, self._grpc_token, self._tls_ca_file)
        self._stub = orchestrator_pb2_grpc.OrchestratorStub(self._channel)

        resp = await self._stub.RegisterWorker(
            orchestrator_pb2.RegisterWorkerRequest(
                pool=self._pool,
                capabilities=list(self._workflows.keys()),
                max_concurrency=4,
            )
        )
        self._worker_id = resp.worker_id
        logger.info("registered worker %s in pool %s", self._worker_id, self._pool)

        self._nc = await nats.connect(self._nats_url)
        self._js = self._nc.jetstream()

    async def _disconnect(self) -> None:
        self._running = False
        if self._nc is not None:
            await self._nc.drain()
            self._nc = None
        if self._channel is not None:
            await self._channel.close()
            self._channel = None

    async def run(self) -> None:
        """Enter the NATS consume loop. Blocks until cancelled."""
        if self._js is None or self._stub is None:
            raise RuntimeError("RemoteEngine not connected; use async with")

        self._running = True
        subject = f"helix.tasks.dispatch.{self._pool}"

        # Start heartbeat background task
        hb_task = asyncio.create_task(self._heartbeat_loop())

        try:
            sub = await self._js.subscribe(subject, durable=f"worker-{self._pool}")
            async for msg in sub.messages:
                if not self._running:
                    await msg.nak()
                    break
                envelope = types_pb2.TaskEnvelope()
                envelope.ParseFromString(msg.data)
                await msg.ack()
                asyncio.create_task(self._handle_envelope(envelope))
        finally:
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass

    async def _heartbeat_loop(self) -> None:
        """Send heartbeats every 10 seconds."""
        if self._stub is None:
            return

        async def request_iter() -> Any:
            while self._running:
                yield orchestrator_pb2.HeartbeatRequest(
                    worker_id=self._worker_id,
                    in_flight=0,
                    capacity=4,
                )
                await asyncio.sleep(10)

        try:
            async for _ in self._stub.Heartbeat(request_iter()):
                pass
        except grpc.aio.AioRpcError as e:
            logger.warning("heartbeat stream ended: %s", e)

    async def _handle_envelope(self, envelope: types_pb2.TaskEnvelope) -> None:
        """Execute a single task envelope and report completion.

        Guarded by the exactly-once sentinel: a duplicate delivery of the same
        ``(task_id, attempt)`` is skipped so the handler body runs once. The
        orchestrator's CompleteTask remains idempotent as a second line of defense.
        """
        task_id = envelope.task_id
        attempt = envelope.attempt_number

        if not await self._idempotency.begin(task_id, attempt, owner=self._worker_id):
            logger.info("skipping duplicate delivery of task %s attempt %d", task_id, attempt)
            return

        handler = self._workflows.get(envelope.workflow_name)

        if handler is None:
            # Permanent failure — keep the sentinel so duplicates do not re-run.
            await self._idempotency.complete(task_id, attempt)
            await self._complete(
                task_id=task_id,
                attempt=attempt,
                status="failed",
                output=b"{}",
                error=f"unknown workflow {envelope.workflow_name!r}",
                span_id="",
                duration_ms=0,
            )
            return

        input_data: dict[str, Any] = json.loads(envelope.input_json or b"{}")
        start_ms = int(time.monotonic() * 1000)
        span_id = uuid.uuid4().hex

        assert self._stub is not None
        token = _current_task.set(_TaskCtx(task_id=task_id, attempt=attempt, stub=self._stub))
        meta = TaskMeta(
            run_id=envelope.run_id, task_id=task_id, worker_id=self._worker_id, attempt=attempt
        )
        meta_token = current_task_meta.set(meta)
        span_attrs = meta.span_attrs()
        if isinstance(question := input_data.get("question"), str):
            span_attrs["question"] = question  # the labelled miner joins on it
        workflow_span = OtelSpanExporter(
            envelope.workflow_name, span_attrs, trace_id=envelope.trace_id
        )
        try:
            with workflow_span:
                result = await handler(**input_data)
            duration_ms = int(time.monotonic() * 1000) - start_ms
            output_json = json.dumps(
                result if isinstance(result, dict) else {"result": str(result)}
            ).encode()
            await self._idempotency.complete(task_id, attempt)
            await self._complete(
                task_id=task_id,
                attempt=attempt,
                status="succeeded",
                output=output_json,
                error="",
                span_id=workflow_span.span_id or span_id,
                duration_ms=duration_ms,
            )
        except Exception as exc:  # noqa: BLE001
            duration_ms = int(time.monotonic() * 1000) - start_ms
            logger.exception("task %s failed: %s", task_id, exc)
            # Transient failure — release the claim so a retry can re-run.
            await self._idempotency.release(task_id, attempt)
            await self._complete(
                task_id=task_id,
                attempt=attempt,
                status="failed",
                output=b"{}",
                error=str(exc),
                span_id=workflow_span.span_id or span_id,
                duration_ms=duration_ms,
            )
        finally:
            current_task_meta.reset(meta_token)
            _current_task.reset(token)

    async def _complete(
        self,
        *,
        task_id: str,
        attempt: int,
        status: str,
        output: bytes,
        error: str,
        span_id: str,
        duration_ms: int,
    ) -> None:
        if self._stub is None:
            return
        result = types_pb2.TaskResult(
            task_id=task_id,
            attempt_number=attempt,
            worker_id=self._worker_id,
            status=status,
            output_json=output,
            error=error,
            span_id=span_id,
            duration_ms=duration_ms,
        )
        try:
            resp = await self._stub.CompleteTask(
                orchestrator_pb2.CompleteTaskRequest(result=result)
            )
            logger.info("task %s completed: %s", task_id, resp.disposition)
        except grpc.aio.AioRpcError as e:
            logger.error("CompleteTask RPC failed for %s: %s", task_id, e)
