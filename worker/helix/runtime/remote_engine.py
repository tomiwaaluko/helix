"""Remote engine — connects a Python worker to the Go orchestrator.

The worker pulls TaskEnvelopes from NATS JetStream, executes the workflow handler
in local mode (no current_engine set), and reports completion via gRPC
CompleteTask. The Go orchestrator owns all state; this process owns execution.

Delivery is at-least-once: a message is acked only after CompleteTask returns, and
``in_progress`` keeps it alive while the handler runs. A worker that dies leaves it
unacked, so NATS redelivers it after ``ack_wait``, up to ``max_deliver`` times. A
failed report is retried on its own; it never re-runs the handler. Every Redis call
for a delivery has a deadline, so a stalled Redis cannot stop the keepalive.

Task leases are opt-in (``task_leases=True``). The worker then claims each attempt
before running it and renews its leases by heartbeat; an orchestrator without leases
answers ``UNIMPLEMENTED`` and the delivery runs as below. Without leases the worker
never calls the orchestrator before a handler, so an orchestrator outage delays the
report and nothing else, and a workflow registered with ``at_most_once`` is acked
before its handler runs.

Usage (via ``make worker`` / ``python -m helix.worker``):

    async with RemoteEngine(
        orchestrator_url="grpc://localhost:50051",
        nats_url="nats://localhost:4222",
        pool="deep_research",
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
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import grpc
import nats
import nats.js
import nats.js.errors
from google.protobuf.message import DecodeError
from nats.js.api import AckPolicy, ConsumerConfig, ConsumerInfo, DeliverPolicy

from helix.logging import SpanLogger
from helix.otel import OtelSpanExporter
from helix.runtime.context import TaskMeta, current_task_meta
from helix.runtime.idempotency import Claim, Idempotency

if TYPE_CHECKING:
    from nats.aio.msg import Msg
    from redis.asyncio import Redis

# Proto stubs live in helix/v1/ — generated, do not edit by hand.
from helix.v1 import orchestrator_pb2, orchestrator_pb2_grpc, types_pb2

logger = logging.getLogger(__name__)

WorkflowHandler = Callable[..., Coroutine[Any, Any, Any]]

_STREAM = "HELIX_TASKS"  # created by the orchestrator (internal/dispatch/nats.go)
_STREAM_NOT_FOUND = 10059
_REPORT_RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0)  # the last one repeats
_REPORT_TIMEOUT_S = 30.0
_CLAIM_TIMEOUT_S = 5.0
# A claim whose response was lost may hold a lease that no heartbeat renews yet. The same
# worker ID renews it, so the retries finish well inside one lease (30 s) when they can.
_CLAIM_RETRY_DELAYS = (0.2, 0.5, 1.0, 2.0, 4.0)
_HEARTBEAT_INTERVAL_S = 10.0
# The server answers every heartbeat. With no answer this long after one was due, the
# stream is replaced: 10 s + 10 s + the reconnect pause still leaves time to renew a lease.
_HEARTBEAT_RESPONSE_TIMEOUT_S = 10.0
_HEARTBEAT_RECONNECT_S = 1.0
_ACK_SYNC_TIMEOUT_S = 5.0
# A Redis call for a delivery is abandoned after ack_wait divided by this, so the keepalive
# period stays at most ack_wait/3 + ack_wait/6 however long Redis stalls.
_REDIS_BUDGET_DIVISOR = 6
_LOGGED_RESULT_CHARS = 4096

# Outage and auth codes are retried without limit, so an outage never costs a result: the
# delivery stays in progress and uses no redelivery. INTERNAL is among them because older
# orchestrators answer it while their database is down. INVALID_ARGUMENT and
# RESOURCE_EXHAUSTED reject the result itself; any other code will not succeed on retry.
_RETRY_CODES = frozenset(
    {
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.DEADLINE_EXCEEDED,
        grpc.StatusCode.INTERNAL,
        grpc.StatusCode.UNKNOWN,
        grpc.StatusCode.ABORTED,
        grpc.StatusCode.CANCELLED,
    }
)
_REJECTED_CODES = frozenset({grpc.StatusCode.INVALID_ARGUMENT, grpc.StatusCode.RESOURCE_EXHAUSTED})
_AUTH_CODES = frozenset({grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED})


class _Report(Enum):
    REPORTED = auto()  # CompleteTask returned a disposition
    PERMANENT = auto()  # it never will


@dataclass
class _TaskCtx:
    task_id: str
    attempt: int
    worker_id: str
    stub: orchestrator_pb2_grpc.OrchestratorStub
    can_promote: Callable[[], Awaitable[bool]] | None = None


_current_task: ContextVar[_TaskCtx | None] = ContextVar("_current_task", default=None)


async def emit_task_checkpoint(phase: str, *, config: dict[str, object] | None = None) -> None:
    """Emit a phase-progress checkpoint from inside a running workflow handler.

    Sends the phase and any training config as JSON state so the orchestrator
    can update the linked jobs. Does nothing outside a remote-engine task context.
    """
    ctx = _current_task.get()
    if ctx is None:
        return
    state: dict[str, object] = {"phase": phase}
    if config is not None:
        state["config"] = config
    try:
        await ctx.stub.Checkpoint(
            orchestrator_pb2.CheckpointRequest(
                task_id=ctx.task_id,
                attempt_number=ctx.attempt,
                worker_id=ctx.worker_id,
                state=json.dumps(state).encode(),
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
        ack_wait_s: float = 30.0,
        max_deliver: int = 5,
        max_concurrency: int = 4,
        report_retry_delays: tuple[float, ...] = _REPORT_RETRY_DELAYS,
        fetch_timeout_s: float = 5.0,
        task_leases: bool = False,
        claim_retry_delays: tuple[float, ...] = _CLAIM_RETRY_DELAYS,
        heartbeat_interval_s: float = _HEARTBEAT_INTERVAL_S,
        heartbeat_response_timeout_s: float = _HEARTBEAT_RESPONSE_TIMEOUT_S,
    ) -> None:
        if ack_wait_s <= 0 or max_deliver < 1 or max_concurrency < 1:
            raise ValueError("ack_wait_s, max_deliver and max_concurrency must be positive")
        if not report_retry_delays:
            raise ValueError("report_retry_delays must not be empty")
        self._orchestrator_url = orchestrator_url
        self._grpc_token = grpc_token
        self._tls_ca_file = tls_ca_file
        self._nats_url = nats_url
        self._pool = pool
        self._workflows: dict[str, WorkflowHandler] = {}
        self._at_most_once: set[str] = set()
        self._worker_id: str = ""
        self._channel: grpc.aio.Channel | None = None
        self._stub: orchestrator_pb2_grpc.OrchestratorStub | None = None
        self._nc: nats.NATS | None = None
        self._js: nats.js.JetStreamContext | None = None
        self._span_logger = SpanLogger()
        self._redis = redis
        # ack_wait and max_deliver are replaced by the consumer's own values in run().
        self._ack_wait_s = ack_wait_s
        self._max_deliver = max_deliver
        self._max_concurrency = max_concurrency
        self._report_retry_delays = report_retry_delays
        self._fetch_timeout_s = fetch_timeout_s
        self._task_leases = task_leases
        self._claim_retry_delays = claim_retry_delays
        self._heartbeat_interval_s = heartbeat_interval_s
        self._heartbeat_response_timeout_s = heartbeat_response_timeout_s
        self._register_lock = asyncio.Lock()
        # Exactly-once sentinel; a no-op when redis is None (M2 behavior).
        self._idempotency = Idempotency(redis, ttl_s=ack_wait_s)
        self._inflight: set[asyncio.Task[None]] = set()
        self._claiming: set[tuple[str, int]] = set()
        self._leased: set[tuple[str, int]] = set()
        self._active_handlers: dict[tuple[str, int], set[asyncio.Task[Any]]] = {}
        self._cancelled_handlers: set[asyncio.Task[Any]] = set()
        # Tasks whose report is rejected for auth; no new work is fetched meanwhile.
        self._auth_failing: set[str] = set()
        self._fetch_allowed = asyncio.Event()
        self._fetch_allowed.set()
        self._running = False
        self._shutting_down = False
        self._sub: nats.js.JetStreamContext.PullSubscription | None = None

    def register_workflow(
        self, name: str, handler: WorkflowHandler, *, at_most_once: bool = False
    ) -> None:
        """Register *handler*; ``at_most_once`` is for work that must never run twice."""
        self._workflows[name] = handler
        if at_most_once:
            self._at_most_once.add(name)
        else:
            self._at_most_once.discard(name)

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
        await self._register()

        self._nc = await nats.connect(self._nats_url)
        self._js = self._nc.jetstream()

    async def _register(self) -> None:
        assert self._stub is not None
        resp = await self._stub.RegisterWorker(
            orchestrator_pb2.RegisterWorkerRequest(
                pool=self._pool,
                capabilities=list(self._workflows.keys()),
                max_concurrency=self._max_concurrency,
            )
        )
        self._worker_id = resp.worker_id
        logger.info("registered worker %s in pool %s", self._worker_id, self._pool)

    async def _reregister(self, stale_id: str) -> None:
        """Replace a worker ID that the orchestrator no longer knows.

        Concurrent callers that saw the same stale ID register once. A delivery that is
        already running keeps the ID it started with.
        """
        async with self._register_lock:
            if self._worker_id != stale_id:
                return
            logger.warning("orchestrator does not know worker %s; registering again", stale_id)
            await self._register()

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
        self._shutting_down = False
        hb_task = asyncio.create_task(self._heartbeat_loop())

        try:
            durable = await self._ensure_consumer()
            sub = self._sub = await self._js.pull_subscribe_bind(durable=durable, stream=_STREAM)
            slots = asyncio.Semaphore(self._max_concurrency)

            def _finished(task: asyncio.Task[None]) -> None:
                self._inflight.discard(task)
                slots.release()

            while self._running:
                await slots.acquire()
                await self._fetch_allowed.wait()
                try:
                    # One message per free slot: a larger batch holds the first message,
                    # without in_progress, until the batch fills or the fetch expires.
                    msgs = await sub.fetch(batch=1, timeout=self._fetch_timeout_s)
                except TimeoutError:
                    slots.release()
                    continue
                except Exception:  # noqa: BLE001
                    slots.release()
                    if self._nc is None or self._nc.is_closed:
                        raise
                    logger.warning("fetch from %s failed; retrying", durable, exc_info=True)
                    await asyncio.sleep(1)
                    continue
                task = asyncio.create_task(self._process(msgs[0]))
                self._inflight.add(task)
                task.add_done_callback(_finished)
        finally:
            self._shutting_down = True
            await self._stop_pulling()  # before the cancelled deliveries nak
            tasks = list(self._inflight)
            for task in tasks:
                # A second cancel would interrupt the nak of an already cancelled task.
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass

    async def _stop_pulling(self) -> None:
        """Drop the pull subscription, so that no nak is redelivered to this worker.

        A fetch leaves a request open on the server after it is cancelled here. A nak sent
        while that request's inbox is still subscribed redelivers to it, where nothing reads
        the message until ``ack_wait`` expires, or for good on the final delivery.
        """
        sub, self._sub = self._sub, None
        if sub is None:
            return
        try:
            await sub.unsubscribe()  # queues UNSUB before it first yields
        except Exception:  # noqa: BLE001
            logger.warning("could not drop the pull subscription", exc_info=True)

    async def _ensure_consumer(self) -> str:
        """Create the pool's pull consumer if missing and adopt its delivery settings."""
        assert self._js is not None
        durable = f"worker-{self._pool}-pull"
        info = await self._consumer_info(durable)
        if info is None:
            config = ConsumerConfig(
                name=durable,
                durable_name=durable,
                filter_subject=f"helix.tasks.dispatch.{self._pool}",
                ack_policy=AckPolicy.EXPLICIT,
                ack_wait=self._ack_wait_s,
                max_deliver=self._max_deliver,
                deliver_policy=DeliverPolicy.ALL,
            )
            # Upgrade: resume after the old push consumer instead of replaying history.
            legacy = await self._consumer_info(f"worker-{self._pool}")
            if legacy is not None:
                floor = legacy.ack_floor.stream_seq if legacy.ack_floor else 0
                config.deliver_policy = DeliverPolicy.BY_START_SEQUENCE
                config.opt_start_seq = floor + 1
            try:
                info = await self._js.add_consumer(_STREAM, config=config)
            except nats.js.errors.APIError:
                info = await self._consumer_info(durable)  # another worker created it
                if info is None:
                    raise
        await self._delete_legacy_consumer()
        assert info.config is not None
        if info.config.ack_wait:
            self._ack_wait_s = float(info.config.ack_wait)
        self._max_deliver = info.config.max_deliver or -1  # -1: unlimited
        self._idempotency = Idempotency(self._redis, ttl_s=self._ack_wait_s)
        logger.info(
            "consuming %s: ack_wait=%ss max_deliver=%d",
            durable,
            self._ack_wait_s,
            self._max_deliver,
        )
        return durable

    async def _consumer_info(self, name: str) -> ConsumerInfo | None:
        assert self._js is not None
        try:
            return await self._js.consumer_info(_STREAM, name)
        except nats.js.errors.NotFoundError as e:
            if e.err_code == _STREAM_NOT_FOUND:
                raise
            return None

    async def _delete_legacy_consumer(self) -> None:
        """Delete the old push consumer, which the pull consumer has replaced."""
        assert self._js is not None
        legacy = f"worker-{self._pool}"
        try:
            await self._js.delete_consumer(_STREAM, legacy)
        except nats.js.errors.NotFoundError:
            pass  # never existed, or another worker deleted it
        except Exception:  # noqa: BLE001
            logger.warning("could not delete legacy consumer %s", legacy, exc_info=True)
        else:
            logger.info("deleted legacy consumer %s", legacy)

    async def _heartbeat_loop(self) -> None:
        """Keep a heartbeat stream open: one request every 10 seconds, each answered."""
        if self._stub is None:
            return
        while self._running:
            try:
                stale_id = await self._heartbeat_stream()
                if stale_id is not None:
                    await self._reregister(stale_id)
            except grpc.aio.AioRpcError as e:
                logger.warning("could not register again: %s", e.code())
            except Exception:  # noqa: BLE001
                logger.exception("heartbeat failed; reconnecting")
            # A connection or replica failure must not stop later lease renewals.
            if self._running:
                await asyncio.sleep(_HEARTBEAT_RECONNECT_S)

    async def _heartbeat_stream(self) -> str | None:
        """Run one stream until it ends, fails or stops answering.

        A stream can stay open with no gRPC error while its responses stop, and leases
        then expire unrenewed. An overdue response therefore ends the stream so that the
        caller opens a new one. Returns the worker ID that the orchestrator rejected as
        unregistered, if that is why the stream ended.
        """
        assert self._stub is not None
        sent_id = self._worker_id

        async def requests() -> AsyncIterator[orchestrator_pb2.HeartbeatRequest]:
            nonlocal sent_id
            while self._running:
                request = self._heartbeat_request()
                sent_id = request.worker_id
                yield request
                await asyncio.sleep(self._heartbeat_interval_s)

        call = self._stub.Heartbeat(requests())
        responses = aiter(call)
        overdue_s = self._heartbeat_interval_s + self._heartbeat_response_timeout_s
        try:
            while True:
                response = await asyncio.wait_for(anext(responses), timeout=overdue_s)
                for ref in response.cancel_tasks:
                    self._cancel_in_flight(ref.task_id, ref.attempt_number)
        except StopAsyncIteration:
            return None
        except TimeoutError:
            logger.warning("no heartbeat response for %gs; reconnecting", overdue_s)
            return None
        except grpc.aio.AioRpcError as e:
            logger.warning("heartbeat stream ended: %s", e)
            return sent_id if e.code() is grpc.StatusCode.FAILED_PRECONDITION else None
        finally:
            # An async generator stub in tests has no cancel().
            if callable(cancel := getattr(call, "cancel", None)):
                cancel()

    def _cancel_in_flight(self, task_id: str, attempt_number: int) -> None:
        targets = (
            [(task_id, attempt_number)]
            if attempt_number > 0
            else [k for k in self._active_handlers if k[0] == task_id]
        )
        for key in targets:
            for task in self._active_handlers.get(key, ()):
                if task.done() or task in self._cancelled_handlers:
                    continue
                self._cancelled_handlers.add(task)
                if not task.cancelling():
                    task.cancel()

    def _heartbeat_request(self) -> orchestrator_pb2.HeartbeatRequest:
        in_flight = sorted(self._leased | self._active_handlers.keys())
        return orchestrator_pb2.HeartbeatRequest(
            worker_id=self._worker_id,
            in_flight=len(self._inflight),
            capacity=self._max_concurrency,
            in_flight_tasks=[
                types_pb2.TaskRef(task_id=task_id, attempt_number=attempt)
                for task_id, attempt in in_flight
            ],
        )

    async def _send_claim(
        self, task_id: str, attempt: int, worker_id: str, *, reregister_on_unknown: bool
    ) -> tuple[orchestrator_pb2.ClaimTaskResponse | None, str]:
        assert self._stub is not None
        failures = 0
        reregistered = False
        while True:
            current_worker_id = self._worker_id if reregister_on_unknown else worker_id
            try:
                response = await self._stub.ClaimTask(
                    orchestrator_pb2.ClaimTaskRequest(
                        task_id=task_id, attempt_number=attempt, worker_id=current_worker_id
                    ),
                    timeout=_CLAIM_TIMEOUT_S,
                )
            except grpc.aio.AioRpcError as err:
                code = err.code()
                if code is grpc.StatusCode.UNIMPLEMENTED:
                    return None, current_worker_id
                if (
                    reregister_on_unknown
                    and code is grpc.StatusCode.FAILED_PRECONDITION
                    and not reregistered
                ):
                    reregistered = True
                    await self._reregister(current_worker_id)
                    continue
                if code not in _RETRY_CODES or failures >= len(self._claim_retry_delays):
                    raise
                delay = self._claim_retry_delays[failures]
                failures += 1
                logger.warning(
                    "ClaimTask for %s attempt %d failed (%s); retrying in %ss",
                    task_id,
                    attempt,
                    code.name,
                    delay,
                )
                await asyncio.sleep(delay)
            else:
                return response, current_worker_id

    async def _can_promote(self, key: tuple[str, int], owner_id: str) -> bool:
        """Check the task immediately before the alias swap, even with leases disabled."""
        if self._task_leases and not await self._reclaim_task(key, owner_id):
            return False

        task_id, attempt = key
        ref = types_pb2.TaskRef(task_id=task_id, attempt_number=attempt)

        async def request() -> AsyncIterator[orchestrator_pb2.HeartbeatRequest]:
            yield orchestrator_pb2.HeartbeatRequest(
                worker_id=owner_id,
                in_flight=len(self._inflight),
                capacity=self._max_concurrency,
                in_flight_tasks=[ref],
            )

        assert self._stub is not None
        # Retried, so that one dropped heartbeat does not discard a finished training run.
        delays = iter(self._claim_retry_delays)
        while True:
            call = self._stub.Heartbeat(request())
            try:
                async with asyncio.timeout(self._heartbeat_response_timeout_s):
                    response = await anext(aiter(call))
                break
            except (grpc.aio.AioRpcError, TimeoutError, StopAsyncIteration) as err:
                delay = next(delays, None)
                if delay is None:
                    raise RuntimeError(
                        "pre-swap heartbeat could not confirm task liveness"
                    ) from err
                logger.warning(
                    "pre-swap heartbeat for %s attempt %d failed; retrying in %ss",
                    task_id,
                    attempt,
                    delay,
                )
                await asyncio.sleep(delay)
            finally:
                if callable(cancel := getattr(call, "cancel", None)):
                    cancel()
        return not any(
            cancelled.task_id == task_id and cancelled.attempt_number in (0, attempt)
            for cancelled in response.cancel_tasks
        )

    async def _reclaim_task(self, key: tuple[str, int], owner_id: str) -> bool:
        """Re-check a task's lease before a promotion swap; False aborts the swap."""
        task_id, attempt = key
        try:
            response, _ = await self._send_claim(
                task_id, attempt, owner_id, reregister_on_unknown=False
            )
        except grpc.aio.AioRpcError as err:
            logger.warning(
                "pre-swap ClaimTask for %s attempt %d failed (%s); aborting swap",
                task_id,
                attempt,
                err.code().name,
            )
            return False
        if response is None:
            return True
        if response.disposition != "granted":
            logger.info(
                "pre-swap ClaimTask for %s attempt %d returned %s; aborting swap",
                task_id,
                attempt,
                response.disposition,
            )
            return False
        return True

    async def _claim_task(
        self, key: tuple[str, int]
    ) -> tuple[orchestrator_pb2.ClaimTaskResponse | None, str]:
        """Claim *key*. Returns the response and the worker ID that made the claim.

        A response of None means the orchestrator has no task leases. A claim that fails
        with an outage code may have committed with its response lost, so it is retried
        at once under the same worker ID, which the orchestrator treats as a renewal.
        Waiting for redelivery instead would let that lease expire with no handler run.
        A worker ID the orchestrator no longer knows is replaced once. Raises the last
        error when the retries run out.
        """
        if key in self._claiming or key in self._leased:
            # ClaimTask lets an owner retry a lost response. Two deliveries in this
            # process share that owner ID, so keep their handlers mutually exclusive.
            return orchestrator_pb2.ClaimTaskResponse(disposition="held"), self._worker_id
        task_id, attempt = key
        self._claiming.add(key)
        try:
            return await self._send_claim(
                task_id, attempt, self._worker_id, reregister_on_unknown=True
            )
        finally:
            self._claiming.remove(key)

    async def _process(self, msg: Msg) -> None:
        """Run one delivery and settle it.

        With task leases, a superseded attempt is acked without running and a held
        attempt is nak'd with a delay. Without them, or when the orchestrator has none,
        the Redis claim guards the run and an at-most-once delivery is acked before it.
        """
        envelope = types_pb2.TaskEnvelope()
        try:
            envelope.ParseFromString(msg.data)
        except DecodeError:
            logger.error("dropping undecodable task message", exc_info=True)
            await msg.term()
            return

        task_id = envelope.task_id
        attempt = envelope.attempt_number
        key = (task_id, attempt)
        at_most_once = envelope.workflow_name in self._at_most_once
        # Registering again replaces self._worker_id. This delivery keeps one ID for its
        # Redis claim and its result; a granted lease uses the ID that claimed it.
        worker_id = self._worker_id
        ticker = asyncio.create_task(
            self._keepalive(msg, task_id, attempt, worker_id, in_progress=not at_most_once)
        )
        claimed = leased = acked = False
        outcome: _Report | None = None
        nak_delay: float | None = self._ack_wait_s
        try:
            if self._task_leases:
                lease, owner_id = await self._claim_task(key)
                if lease is not None:
                    if lease.disposition == "superseded":
                        outcome = _Report.REPORTED
                    elif lease.disposition == "granted":
                        self._leased.add(key)
                        leased = True
                        outcome = await self._handle_envelope(envelope, owner_id)
                    elif lease.disposition == "held":
                        nak_delay = lease.lease_seconds or self._ack_wait_s
                    else:
                        logger.error("unknown lease disposition for task %s: %s", task_id, lease)
                    return

            try:
                async with self._redis_deadline():
                    claim = await self._idempotency.claim(task_id, attempt, worker_id)
            except Exception:  # noqa: BLE001
                # Redis down or stalled: run unguarded rather than nak until NATS drops the task;
                # the orchestrator's CompleteTask still rejects a duplicate result.
                logger.warning(
                    "claim failed for task %s; running unguarded", task_id, exc_info=True
                )
                claim = Claim("acquired", 0)
            if claim.state == "done":
                logger.info("task %s attempt %d already settled", task_id, attempt)
                outcome = _Report.REPORTED
            elif claim.state == "acquired":
                claimed = True
                if at_most_once:
                    # Confirmed by the server, so a crash from here on cannot redeliver.
                    await msg.ack_sync(timeout=_ACK_SYNC_TIMEOUT_S)
                    acked = True
                outcome = await self._handle_envelope(envelope, worker_id)
            else:
                nak_delay = claim.ttl_ms / 1000 + 1
                if self._final_delivery(msg):
                    logger.error(
                        "task %s attempt %d is claimed elsewhere on its final delivery; NATS "
                        "will drop it and the claim owner is expected to report",
                        task_id,
                        attempt,
                    )
        except asyncio.CancelledError:
            nak_delay = None  # shutting down: redeliver now
            raise
        except grpc.aio.AioRpcError as err:
            if err.code() is grpc.StatusCode.INVALID_ARGUMENT:
                outcome = _Report.PERMANENT
            logger.warning("could not claim task %s attempt %d: %s", task_id, attempt, err.code())
        except Exception:  # noqa: BLE001
            logger.exception("processing task %s attempt %d failed", task_id, attempt)
        finally:
            if leased:
                self._leased.remove(key)
            # Stopped first: a late refresh would shorten the "done" TTL.
            ticker.cancel()
            await asyncio.wait([ticker])
            await self._settle(
                msg,
                task_id,
                attempt,
                worker_id,
                claimed=claimed,
                acked=acked,
                outcome=outcome,
                nak_delay=nak_delay,
            )

    async def _settle(
        self,
        msg: Msg,
        task_id: str,
        attempt: int,
        worker_id: str,
        *,
        claimed: bool,
        acked: bool,
        outcome: _Report | None,
        nak_delay: float | None,
    ) -> None:
        """Ack, term or nak the delivery and settle its claim. Never raises.

        No *outcome* means there is no reported result: give up the claim so that a
        redelivery can run, unless the message was already *acked*.
        """
        if claimed:
            try:
                async with self._redis_deadline():
                    if outcome is None:
                        await self._idempotency.release(task_id, attempt, worker_id)
                    else:
                        await self._idempotency.complete(task_id, attempt)
            except Exception:  # noqa: BLE001
                logger.warning("could not update the claim on task %s", task_id, exc_info=True)
        if acked:
            if outcome is None:
                logger.error(
                    "at-most-once task %s attempt %d abandoned; it will not be redelivered "
                    "and stays unfinished",
                    task_id,
                    attempt,
                )
            return
        try:
            if outcome is _Report.REPORTED:
                await msg.ack()
            elif outcome is _Report.PERMANENT:
                await msg.term()
            else:
                if claimed and self._final_delivery(msg):
                    logger.error(
                        "task %s attempt %d unreported on its final delivery; NATS will drop it",
                        task_id,
                        attempt,
                    )
                # Only shutdown cancels a delivery, and asyncio.run cancels it along with run(),
                # so this may come before run()'s finally. A handler that raised CancelledError
                # by itself leaves cancelling() at zero.
                current = asyncio.current_task()
                if nak_delay is None and current and current.cancelling():
                    await self._stop_pulling()
                await msg.nak(delay=nak_delay)
        except Exception:  # noqa: BLE001
            # Redelivery finds the claim "done", or re-runs and gets "superseded".
            logger.warning("could not settle task %s", task_id, exc_info=True)

    def _redis_deadline(self) -> asyncio.Timeout:
        return asyncio.timeout(self._ack_wait_s / _REDIS_BUDGET_DIVISOR)

    def _final_delivery(self, msg: Msg) -> bool:
        return self._max_deliver > 0 and msg.metadata.num_delivered >= self._max_deliver

    async def _keepalive(
        self, msg: Msg, task_id: str, attempt: int, worker_id: str, *, in_progress: bool
    ) -> None:
        while True:
            await asyncio.sleep(self._ack_wait_s / 3)
            key = (task_id, attempt)
            using_leases = key in self._leased or key in self._claiming
            if not using_leases:
                # Refresh Redis first so it expires by redelivery after a legacy crash.
                try:
                    async with self._redis_deadline():
                        await self._idempotency.refresh(task_id, attempt, worker_id)
                except Exception:  # noqa: BLE001
                    logger.warning("claim refresh failed for task %s", task_id, exc_info=True)
            if not in_progress and not using_leases:
                continue
            try:
                await msg.in_progress()
            except Exception:  # noqa: BLE001
                logger.warning("in_progress failed for task %s", task_id, exc_info=True)

    async def _handle_envelope(self, envelope: types_pb2.TaskEnvelope, worker_id: str) -> _Report:
        """Execute a task envelope and report its result as *worker_id*."""
        task_id = envelope.task_id
        attempt = envelope.attempt_number
        handler = self._workflows.get(envelope.workflow_name)
        report = partial(
            self._complete,
            task_id=task_id,
            attempt=attempt,
            worker_id=worker_id,
            workflow=envelope.workflow_name,
            at_most_once=envelope.workflow_name in self._at_most_once,
        )

        if handler is None:
            return await report(
                status="failed",
                output=b"{}",
                error=f"unknown workflow {envelope.workflow_name!r}",
                span_id="",
                duration_ms=0,
            )

        try:
            input_data: dict[str, Any] = json.loads(envelope.input_json or b"{}")
            if not isinstance(input_data, dict):
                raise ValueError("not a JSON object")
        except ValueError as exc:
            return await report(
                status="failed",
                output=b"{}",
                error=f"invalid input_json: {exc}",
                span_id="",
                duration_ms=0,
            )
        start_ms = int(time.monotonic() * 1000)
        span_id = uuid.uuid4().hex

        key = (task_id, attempt)
        assert self._stub is not None
        token = _current_task.set(
            _TaskCtx(
                task_id=task_id,
                attempt=attempt,
                worker_id=worker_id,
                stub=self._stub,
                can_promote=lambda: self._can_promote(key, worker_id),
            )
        )
        meta = TaskMeta(
            run_id=envelope.run_id, task_id=task_id, worker_id=worker_id, attempt=attempt
        )
        meta_token = current_task_meta.set(meta)
        span_attrs = meta.span_attrs()
        if isinstance(question := input_data.get("question"), str):
            span_attrs["question"] = question  # the labelled miner joins on it
        workflow_span = OtelSpanExporter(
            envelope.workflow_name, span_attrs, trace_id=envelope.trace_id
        )
        current_task = asyncio.current_task()
        if current_task is not None:
            self._active_handlers.setdefault(key, set()).add(current_task)
        try:
            try:
                with workflow_span:
                    result = await handler(**input_data)
                duration_ms = int(time.monotonic() * 1000) - start_ms
                output_json = json.dumps(
                    result if isinstance(result, dict) else {"result": str(result)}
                ).encode()
            finally:
                if current_task is not None:
                    handlers = self._active_handlers[key]
                    handlers.remove(current_task)
                    if not handlers:
                        del self._active_handlers[key]
        except asyncio.CancelledError:
            if current_task in self._cancelled_handlers and not self._shutting_down:
                while current_task.cancelling():
                    current_task.uncancel()
                duration_ms = int(time.monotonic() * 1000) - start_ms
                logger.info("task %s attempt %d cancelled by orchestrator", task_id, attempt)
                return await report(
                    status="cancelled",
                    output=b"{}",
                    error="cancelled",
                    span_id=workflow_span.span_id or span_id,
                    duration_ms=duration_ms,
                )
            raise
        except Exception as exc:  # noqa: BLE001
            duration_ms = int(time.monotonic() * 1000) - start_ms
            logger.exception("task %s failed: %s", task_id, exc)
            return await report(
                status="failed",
                output=b"{}",
                error=str(exc),
                span_id=workflow_span.span_id or span_id,
                duration_ms=duration_ms,
            )
        else:
            return await report(
                status="succeeded",
                output=output_json,
                error="",
                span_id=workflow_span.span_id or span_id,
                duration_ms=duration_ms,
            )
        finally:
            if current_task is not None:
                self._cancelled_handlers.discard(current_task)
            current_task_meta.reset(meta_token)
            _current_task.reset(token)

    async def _complete(
        self,
        *,
        task_id: str,
        attempt: int,
        worker_id: str,
        workflow: str,
        at_most_once: bool,
        status: str,
        output: bytes,
        error: str,
        span_id: str,
        duration_ms: int,
    ) -> _Report:
        """Report a result. An at-most-once result that is lost is logged in full.

        Raises only on cancellation.
        """
        result = types_pb2.TaskResult(
            task_id=task_id,
            attempt_number=attempt,
            worker_id=worker_id,
            status=status,
            output_json=output,
            error=error,
            span_id=span_id,
            duration_ms=duration_ms,
        )
        outcome: _Report | None = None
        try:
            outcome = await self._send_report(result)
            return outcome
        finally:
            # A changed error means the fallback replaced the result.
            if at_most_once and (outcome is not _Report.REPORTED or result.error != error):
                logger.error(
                    "UNREPORTED at-most-once result, reconcile by hand: task_id=%s attempt=%d "
                    "workflow=%s status=%s error=%r output_json=%s",
                    task_id,
                    attempt,
                    workflow,
                    status,
                    error[:_LOGGED_RESULT_CHARS],
                    output.decode(errors="replace")[:_LOGGED_RESULT_CHARS],
                )

    async def _send_report(self, result: types_pb2.TaskResult) -> _Report:
        """Send *result*, retrying only the report until it can no longer succeed.

        A result the orchestrator rejects as invalid or too large is replaced once by a
        small ``failed`` one. ``superseded`` also counts as reported.
        """
        assert self._stub is not None
        task_id = result.task_id
        replaced = False
        failures = 0
        try:
            while True:
                try:
                    resp = await self._stub.CompleteTask(
                        orchestrator_pb2.CompleteTaskRequest(result=result),
                        timeout=_REPORT_TIMEOUT_S,
                    )
                except grpc.aio.AioRpcError as e:
                    code = e.code()
                    fallback = None
                    if code in _AUTH_CODES:
                        self._pause_fetching(task_id, code)
                    elif code in _REJECTED_CODES and not replaced:
                        if code is grpc.StatusCode.RESOURCE_EXHAUSTED:
                            fallback = f"result too large to report ({result.ByteSize()} bytes)"
                        else:
                            details = (e.details() or "").replace("\x00", "")[:500]
                            fallback = f"result rejected: {details}"
                    elif code not in _RETRY_CODES:
                        logger.error(
                            "CompleteTask for %s failed permanently (%s); it stays unfinished: %s",
                            task_id,
                            code.name,
                            e.details(),
                        )
                        return _Report.PERMANENT
                    if fallback is not None:
                        logger.error("reporting task %s as failed: %s", task_id, fallback)
                        result.status = "failed"
                        result.output_json = b"{}"
                        result.error = fallback
                        replaced = True
                        continue
                    delays = self._report_retry_delays
                    delay = delays[min(failures, len(delays) - 1)]
                    failures += 1
                    logger.warning(
                        "CompleteTask for %s failed (%s); retrying in %ss",
                        task_id,
                        code.name,
                        delay,
                    )
                    await asyncio.sleep(delay)
                except Exception:  # noqa: BLE001
                    logger.exception("CompleteTask for %s raised; it stays unfinished", task_id)
                    return _Report.PERMANENT
                else:
                    logger.info("task %s completed: %s", task_id, resp.disposition)
                    self._auth_failing.clear()
                    return _Report.REPORTED
        finally:
            self._auth_failing.discard(task_id)
            if not self._auth_failing:
                self._fetch_allowed.set()

    def _pause_fetching(self, task_id: str, code: grpc.StatusCode) -> None:
        if not self._auth_failing:
            logger.error(
                "orchestrator rejected a report (%s): pausing task fetch until one succeeds",
                code.name,
            )
        self._auth_failing.add(task_id)
        self._fetch_allowed.clear()
