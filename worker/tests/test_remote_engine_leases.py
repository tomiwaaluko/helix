"""Task lease behaviour of the remote engine: opt-in claims, retries, registration, heartbeats."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import grpc
import pytest
from test_remote_engine_ack import _KEY, Harness

from helix.runtime import remote_engine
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
