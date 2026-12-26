"""Task lease behaviour of the remote engine: opt-in claims, retries, registration, heartbeats."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import grpc
import pytest
from test_remote_engine_ack import _KEY, Harness

from helix.runtime import remote_engine
from helix.runtime.idempotency import Idempotency
from helix.runtime.remote_engine import emit_task_checkpoint
from helix.v1 import orchestrator_pb2

_OUTAGE = grpc.StatusCode.UNAVAILABLE
_UNREGISTERED = grpc.StatusCode.FAILED_PRECONDITION


def _rpc_error(code: grpc.StatusCode) -> grpc.aio.AioRpcError:
    return grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata())


# ── claims are opt-in ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("at_most_once", [False, True])
async def test_without_task_leases_an_orchestrator_outage_does_not_stop_the_handler(
    at_most_once: bool,
) -> None:
    h = Harness(at_most_once=at_most_once)
    h.stub.lease_disposition = _OUTAGE  # what ClaimTask would answer, if it were called
    await h.engine._process(h.msg())
    assert h.stub.claims == []
    assert h.events == (["ack_sync"] if at_most_once else []) + ["handler", "reported"] + (
        [] if at_most_once else ["ack"]
    )
    assert h.stub.results[0].status == "succeeded"
    assert not h.engine._heartbeat_request().in_flight_tasks


async def test_task_leases_fall_back_to_the_redis_claim_when_the_server_has_none() -> None:
    h = Harness(task_leases=True)  # the stub answers UNIMPLEMENTED
    await h.engine._process(h.msg())
    assert h.events == ["handler", "reported", "ack"]
    assert len(h.stub.claims) == 1
    assert h.redis.store[_KEY] == b"done"


# ── a claim whose response is lost ────────────────────────────────────────────


@pytest.mark.parametrize(
    "code", ["UNAVAILABLE", "DEADLINE_EXCEEDED", "INTERNAL", "UNKNOWN", "ABORTED", "CANCELLED"]
)
async def test_an_ambiguous_claim_is_retried_at_once_as_the_same_worker(code: str) -> None:
    h = Harness(task_leases=True, claim_retry_delays=(0, 0))
    h.stub.claim_errors = [grpc.StatusCode[code]] * 2
    h.stub.lease_disposition = "granted"
    msg = h.msg()
    await h.engine._process(msg)
    assert h.events == ["handler", "reported", "ack"]  # no nak, so no wait for redelivery
    assert [(c.task_id, c.attempt_number, c.worker_id) for c in h.stub.claims] == [
        ("task-1", 1, "worker-1")
    ] * 3
    assert h.stub.registrations == 0
    assert h.stub.results[0].worker_id == "worker-1"


async def test_claim_retries_wait_out_their_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    async def sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr(remote_engine.asyncio, "sleep", sleep)
    h = Harness(task_leases=True)
    h.stub.claim_errors = [_OUTAGE] * 5
    h.stub.lease_disposition = "granted"
    await h.engine._process(h.msg())
    assert slept == [0.2, 0.5, 1.0, 2.0, 4.0]
    assert sum(slept) + 6 * remote_engine._CLAIM_TIMEOUT_S > 30  # documents the worst case
    assert sum(slept) < 30 / 3  # an orchestrator that refuses at once is given up on early
    assert h.events == ["handler", "reported", "ack"]


async def test_a_claim_that_keeps_failing_falls_back_to_redelivery() -> None:
    h = Harness(task_leases=True, claim_retry_delays=(0, 0))
    h.stub.lease_disposition = _OUTAGE
    msg = h.msg()
    await h.engine._process(msg)
    assert h.events == ["nak"]
    assert msg.nak_delays == [30]
    assert len(h.stub.claims) == 3
    assert h.engine._claiming == set() and h.engine._leased == set()


@pytest.mark.parametrize(
    ("code", "settlement"),
    [("INVALID_ARGUMENT", "term"), ("UNAUTHENTICATED", "nak"), ("PERMISSION_DENIED", "nak")],
)
async def test_a_claim_error_that_cannot_pass_is_not_retried(code: str, settlement: str) -> None:
    h = Harness(task_leases=True, claim_retry_delays=(0, 0))
    h.stub.lease_disposition = grpc.StatusCode[code]
    await h.engine._process(h.msg())
    assert h.events == [settlement]
    assert len(h.stub.claims) == 1


async def test_the_delivery_stays_in_progress_while_a_claim_is_retried() -> None:
    h = Harness(task_leases=True, ack_wait_s=0.03, claim_retry_delays=(0.05,) * 4)
    h.stub.claim_errors = [_OUTAGE] * 4
    h.stub.lease_disposition = "granted"
    await h.engine._process(h.msg())
    assert h.events.count("in_progress") >= 3
    assert h.events[-3:] == ["handler", "reported", "ack"]
    assert not h.redis.store  # the lease replaces the Redis claim


# ── a worker the orchestrator no longer knows ─────────────────────────────────


async def test_an_unregistered_worker_registers_again_and_claims_with_the_new_id() -> None:
    async def handler() -> dict[str, str]:
        await emit_task_checkpoint("training")
        return {}

    h = Harness(handler, task_leases=True, claim_retry_delays=())
    h.stub.claim_errors = [_UNREGISTERED]
    h.stub.lease_disposition = "granted"
    await h.engine._process(h.msg())
    assert h.events == ["handler", "reported", "ack"]
    assert [c.worker_id for c in h.stub.claims] == ["worker-1", "worker-2"]
    assert h.stub.registrations == 1
    assert h.engine._worker_id == "worker-2"
    # The lease owner reports the result and the checkpoints.
    assert h.stub.results[0].worker_id == "worker-2"
    [checkpoint] = h.stub.checkpoints
    assert (checkpoint.task_id, checkpoint.attempt_number, checkpoint.worker_id) == (
        "task-1",
        1,
        "worker-2",
    )
    assert h.engine._heartbeat_request().worker_id == "worker-2"


async def test_a_worker_that_stays_unregistered_leaves_the_task_for_redelivery() -> None:
    h = Harness(task_leases=True, claim_retry_delays=(0, 0))
    h.stub.lease_disposition = _UNREGISTERED
    msg = h.msg()
    await h.engine._process(msg)
    assert h.events == ["nak"]
    assert h.stub.registrations == 1
    assert [c.worker_id for c in h.stub.claims] == ["worker-1", "worker-2"]


async def test_concurrent_deliveries_register_once() -> None:
    h = Harness(task_leases=True, claim_retry_delays=())
    h.stub.claim_errors = [_UNREGISTERED, _UNREGISTERED]
    h.stub.lease_disposition = "superseded"
    await asyncio.gather(h.engine._claim_task(("task-1", 1)), h.engine._claim_task(("task-2", 1)))
    assert h.stub.registrations == 1
    assert sorted(c.worker_id for c in h.stub.claims) == ["worker-1"] * 2 + ["worker-2"] * 2


async def test_a_running_delivery_keeps_its_worker_id_when_the_worker_registers_again() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler() -> dict[str, str]:
        started.set()
        await release.wait()
        await emit_task_checkpoint("training")
        return {}

    h = Harness(handler)
    delivery = asyncio.create_task(h.engine._process(h.msg()))
    await asyncio.wait_for(started.wait(), timeout=2)
    assert h.redis.store[_KEY] == b"worker-1"
    await h.engine._reregister("worker-1")
    assert h.engine._worker_id == "worker-2"
    release.set()
    await delivery
    assert h.events == ["handler", "reported", "ack"]
    assert h.stub.results[0].worker_id == "worker-1"
    assert h.stub.checkpoints[0].worker_id == "worker-1"
    assert h.redis.store[_KEY] == b"done"  # settled by the ID that took the Redis claim


# ── heartbeats ────────────────────────────────────────────────────────────────


class _Streams:
    """Heartbeat streams of a fake orchestrator; each ``script`` entry drives one stream."""

    def __init__(self, *script: str) -> None:
        self.script = list(script)
        self.opened: list[list[str]] = []  # the worker IDs each stream received
        self.closed = 0
        self.two_open = asyncio.Event()

    def __call__(
        self, requests: AsyncIterator[orchestrator_pb2.HeartbeatRequest]
    ) -> AsyncIterator[orchestrator_pb2.HeartbeatResponse]:
        return self._stream(requests, self.script.pop(0) if self.script else "answer")

    async def _stream(
        self, requests: AsyncIterator[orchestrator_pb2.HeartbeatRequest], mode: str
    ) -> AsyncIterator[orchestrator_pb2.HeartbeatResponse]:
        seen: list[str] = []
        self.opened.append(seen)
        if len(self.opened) == 2:
            self.two_open.set()
        try:
            async for request in requests:
                seen.append(request.worker_id)
                if mode == "unregistered":
                    raise _rpc_error(_UNREGISTERED)
                if mode == "stall" and len(seen) > 1:
                    await asyncio.Event().wait()  # open, silent, and no gRPC error
                yield orchestrator_pb2.HeartbeatResponse()
        finally:
            self.closed += 1


async def _beat(h: Harness, streams: _Streams, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_engine, "_HEARTBEAT_RECONNECT_S", 0)
    h.stub.Heartbeat = streams  # type: ignore[method-assign]
    h.engine._running = True
    loop = asyncio.create_task(h.engine._heartbeat_loop())
    try:
        await asyncio.wait_for(streams.two_open.wait(), timeout=5)
        await asyncio.sleep(0.05)  # the second stream has heartbeats of its own
    finally:
        h.engine._running = False
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)


async def test_a_heartbeat_stream_that_stops_answering_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = Harness(heartbeat_interval_s=0.01, heartbeat_response_timeout_s=0.05)
    streams = _Streams("stall")
    await _beat(h, streams, monkeypatch)
    assert len(streams.opened) == 2
    assert len(streams.opened[0]) >= 2  # it was answered, then went silent
    assert streams.opened[1]  # renewals resumed on the new stream
    assert streams.closed == 2  # the silent stream was dropped, not left open


async def test_an_answering_heartbeat_stream_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(heartbeat_interval_s=0.01, heartbeat_response_timeout_s=0.05)
    streams = _Streams()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_beat(h, streams, monkeypatch), timeout=0.3)
    assert len(streams.opened) == 1
    assert len(streams.opened[0]) > 5


async def test_an_unregistered_worker_registers_again_from_its_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = Harness(heartbeat_interval_s=0.01, heartbeat_response_timeout_s=0.05)
    streams = _Streams("unregistered")
    await _beat(h, streams, monkeypatch)
    assert streams.opened[0] == ["worker-1"]
    assert set(streams.opened[1]) == {"worker-2"}
    assert h.stub.registrations == 1


async def test_a_heartbeat_outage_does_not_register_again(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(heartbeat_interval_s=0.01, heartbeat_response_timeout_s=0.05)

    class _Down(_Streams):
        async def _stream(self, requests: Any, mode: str) -> Any:
            async for item in super()._stream(requests, "answer"):
                if mode == "down":
                    raise _rpc_error(_OUTAGE)
                yield item

    streams = _Down("down")
    await _beat(h, streams, monkeypatch)
    assert h.stub.registrations == 0
    assert set(streams.opened[1]) == {"worker-1"}


# ── cancellation propagation (S5.3) ───────────────────────────────────────────


@pytest.mark.parametrize("task_leases", [True, False])
async def test_cancel_during_slow_handler_stops_it_and_reports_cancelled(
    task_leases: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(remote_engine, "_HEARTBEAT_RECONNECT_S", 0)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow() -> dict[str, str]:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    h = Harness(slow, task_leases=task_leases, heartbeat_interval_s=0.01)
    h.stub.lease_disposition = "granted"

    async def cancel_on_second_beat(
        requests: AsyncIterator[orchestrator_pb2.HeartbeatRequest],
    ) -> AsyncIterator[orchestrator_pb2.HeartbeatResponse]:
        seen = 0
        async for req in requests:
            seen += 1
            if seen >= 2 and req.in_flight_tasks:
                yield orchestrator_pb2.HeartbeatResponse(cancel_tasks=list(req.in_flight_tasks))
            else:
                yield orchestrator_pb2.HeartbeatResponse()

    async def complete_task(
        request: orchestrator_pb2.CompleteTaskRequest, **_: Any
    ) -> orchestrator_pb2.CompleteTaskResponse:
        h.stub.attempts.append(request.result)
        h.events.append("reported")
        h.stub.results.append(request.result)
        return orchestrator_pb2.CompleteTaskResponse(disposition="superseded")

    h.stub.Heartbeat = cancel_on_second_beat  # type: ignore[method-assign]
    h.stub.CompleteTask = complete_task  # type: ignore[method-assign]
    h.engine._running = True
    hb = asyncio.create_task(h.engine._heartbeat_loop())
    try:
        delivery = asyncio.create_task(h.engine._process(h.msg()))
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(delivery, timeout=2)
    finally:
        h.engine._running = False
        hb.cancel()
        await asyncio.gather(hb, return_exceptions=True)

    assert cancelled.is_set()
    assert h.events == ["handler", "reported", "ack"]
    assert h.stub.results[0].status == "cancelled"
    assert not h.engine._heartbeat_request().in_flight_tasks


async def test_cancel_before_claim_never_starts_handler() -> None:
    h = Harness(task_leases=True, claim_retry_delays=())
    h.stub.lease_disposition = "superseded"
    await h.engine._process(h.msg())
    assert h.runs == 0
    assert h.events == ["ack"]
    assert h.stub.results == []


@pytest.mark.parametrize("second_finishes", [False, True])
async def test_duplicate_handlers_stay_in_heartbeat_and_each_gets_cancelled(
    second_finishes: bool,
) -> None:
    started: asyncio.Queue[None] = asyncio.Queue()
    first_release = asyncio.Event()
    second_release = asyncio.Event()
    releases = iter([first_release, second_release])

    async def handler() -> dict[str, str]:
        release = next(releases)
        started.put_nowait(None)
        await release.wait()
        return {}

    h = Harness(handler)
    h.engine._idempotency = Idempotency(None, ttl_s=30)
    first = asyncio.create_task(h.engine._process(h.msg()))
    second = None
    try:
        await asyncio.wait_for(started.get(), timeout=2)
        second = asyncio.create_task(h.engine._process(h.msg(num_delivered=2)))
        await asyncio.wait_for(started.get(), timeout=2)
        if second_finishes:
            second_release.set()
            await asyncio.wait_for(second, timeout=2)

        refs = h.engine._heartbeat_request().in_flight_tasks
        assert [(ref.task_id, ref.attempt_number) for ref in refs] == [("task-1", 1)]
        h.engine._cancel_in_flight(refs[0].task_id, refs[0].attempt_number)
        await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
        statuses = ["cancelled", "succeeded" if second_finishes else "cancelled"]
        assert sorted(result.status for result in h.stub.results) == statuses
        assert not h.engine._heartbeat_request().in_flight_tasks
    finally:
        first_release.set()
        second_release.set()
        await asyncio.gather(*(t for t in (first, second) if t is not None), return_exceptions=True)


async def test_cancel_response_ignores_other_attempts_and_already_reporting_tasks() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler() -> dict[str, str]:
        started.set()
        await release.wait()
        return {"answer": "ok"}

    h = Harness(handler, task_leases=True)
    h.stub.lease_disposition = "granted"
    delivery = asyncio.create_task(h.engine._process(h.msg()))
    await asyncio.wait_for(started.wait(), timeout=2)

    # Wrong attempt number must not cancel the active attempt 1.
    h.engine._cancel_in_flight("task-1", 2)
    await asyncio.sleep(0.02)
    assert ("task-1", 1) in h.engine._active_handlers

    release.set()
    await delivery
    assert h.stub.results[0].status == "succeeded"


async def test_reclaim_before_promote_checks_claim_with_task_owner() -> None:
    from helix.runtime.remote_engine import _current_task

    reclaim_results: list[bool] = []

    async def handler() -> dict[str, str]:
        ctx = _current_task.get()
        assert ctx is not None and ctx.can_promote is not None
        reclaim_results.append(await ctx.can_promote())
        reclaim_results.append(await ctx.can_promote())
        return {}

    h = Harness(handler, task_leases=True, claim_retry_delays=())
    h.stub.claim_errors = []
    # First ClaimTask grants the task; first reclaim returns granted; second returns superseded.
    dispositions = ["granted", "granted", "superseded"]

    async def claim_seq(
        request: orchestrator_pb2.ClaimTaskRequest, **_: Any
    ) -> orchestrator_pb2.ClaimTaskResponse:
        h.stub.claims.append(request)
        return orchestrator_pb2.ClaimTaskResponse(disposition=dispositions.pop(0), lease_seconds=30)

    h.stub.ClaimTask = claim_seq  # type: ignore[method-assign]
    await h.engine._process(h.msg())
    assert reclaim_results == [True, False]
    assert len(h.stub.claims) == 3
    assert all(c.worker_id == "worker-1" for c in h.stub.claims)
