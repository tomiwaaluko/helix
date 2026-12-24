"""Ack-after-report behaviour of the remote engine, with fake NATS messages and stub."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import grpc
import pytest
from nats.js.api import DeliverPolicy
from nats.js.errors import NotFoundError
from test_idempotency import FakeRedis

from helix.runtime.remote_engine import RemoteEngine
from helix.v1 import orchestrator_pb2, types_pb2

_KEY = "helix:task:task-1:1"


class FakeMsg:
    def __init__(self, data: bytes, events: list[str], *, num_delivered: int = 1) -> None:
        self.data = data
        self.metadata = SimpleNamespace(num_delivered=num_delivered)
        self.events = events
        self.nak_delays: list[float | None] = []

    async def ack(self) -> None:
        self.events.append("ack")

    async def nak(self, delay: float | None = None) -> None:
        self.events.append("nak")
        self.nak_delays.append(delay)

    async def term(self) -> None:
        self.events.append("term")

    async def in_progress(self) -> None:
        self.events.append("in_progress")


class FakeStub:
    def __init__(self, events: list[str], *, failures: int = 0) -> None:
        self.events = events
        self.failures = failures
        self.results: list[types_pb2.TaskResult] = []

    async def CompleteTask(
        self, request: orchestrator_pb2.CompleteTaskRequest, **_: Any
    ) -> orchestrator_pb2.CompleteTaskResponse:
        if self.failures:
            self.failures -= 1
            self.events.append("report_error")
            raise grpc.aio.AioRpcError(
                grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata()
            )
        self.events.append("reported")
        self.results.append(request.result)
        return orchestrator_pb2.CompleteTaskResponse(disposition="accepted")

    async def Heartbeat(self, requests: Any) -> Any:
        async for _ in requests:
            yield orchestrator_pb2.HeartbeatResponse()


class Harness:
    def __init__(self, handler: Any = None, *, failures: int = 0, **kwargs: Any) -> None:
        self.events: list[str] = []
        self.runs = 0
        self.redis = FakeRedis()
        self.stub = FakeStub(self.events, failures=failures)
        kwargs.setdefault("report_retry_delays", (0, 0))
        self.engine = RemoteEngine(
            orchestrator_url="grpc://x:1",
            nats_url="nats://x:1",
            pool="research",
            redis=self.redis,  # type: ignore[arg-type]
            **kwargs,
        )
        self.engine._worker_id = "worker-1"
        self.engine._stub = self.stub

        async def default() -> dict[str, str]:
            return {"answer": "ok"}

        async def run() -> object:
            self.runs += 1
            self.events.append("handler")
            return await (handler or default)()

        self.engine.register_workflow("wf", run)

    def msg(self, *, workflow: str = "wf", num_delivered: int = 1) -> Any:
        envelope = types_pb2.TaskEnvelope(
            task_id="task-1", run_id="run-1", workflow_name=workflow, attempt_number=1
        )
        return FakeMsg(envelope.SerializeToString(), self.events, num_delivered=num_delivered)


async def test_acks_only_after_the_report_succeeds() -> None:
    h = Harness()
    await h.engine._process(h.msg())
    assert h.events == ["handler", "reported", "ack"]
    assert h.stub.results[0].status == "succeeded"
    assert h.redis.store[_KEY] == b"done"


async def test_claim_error_runs_unguarded_and_acks() -> None:
    h = Harness()

    async def down(*_: Any, **__: Any) -> None:
        raise ConnectionError("redis down")

    h.redis.set = down  # type: ignore[method-assign]
    await h.engine._process(h.msg())
    assert h.events[:3] == ["handler", "reported", "ack"]


async def test_handler_failure_is_reported_then_acked() -> None:
    async def boom() -> None:
        raise RuntimeError("boom")

    h = Harness(boom)
    await h.engine._process(h.msg())
    assert h.events == ["handler", "reported", "ack"]
    assert (h.stub.results[0].status, h.stub.results[0].error) == ("failed", "boom")


async def test_unknown_workflow_is_reported_failed() -> None:
    h = Harness()
    await h.engine._process(h.msg(workflow="nope"))
    assert h.events == ["reported", "ack"]
    assert h.stub.results[0].status == "failed"


async def test_report_is_retried_before_ack() -> None:
    h = Harness(failures=1)
    await h.engine._process(h.msg())
    assert h.events == ["handler", "report_error", "reported", "ack"]


async def test_report_that_keeps_failing_naks_and_releases() -> None:
    h = Harness(failures=99, ack_wait_s=7)
    msg = h.msg()
    await h.engine._process(msg)
    assert h.events == ["handler", "report_error", "report_error", "report_error", "nak"]
    assert msg.nak_delays == [7]
    assert _KEY not in h.redis.store


async def test_in_progress_and_claim_refresh_tick_during_a_slow_handler() -> None:
    ttls: list[int] = []

    async def slow() -> dict[str, str]:
        h.redis.ttls[_KEY] = 1
        await asyncio.sleep(0.3)
        ttls.append(h.redis.ttls[_KEY])
        return {}

    h = Harness(slow, ack_wait_s=0.09)
    await h.engine._process(h.msg())
    assert h.events.count("in_progress") >= 2
    assert h.events[-2:] == ["reported", "ack"]
    assert ttls == [90]
    ticks = h.events.count("in_progress")
    await asyncio.sleep(0.1)
    assert h.events.count("in_progress") == ticks


async def test_held_claim_naks_until_it_can_have_expired() -> None:
    h = Harness()
    await h.redis.set(_KEY, b"other", px=4000)
    msg = h.msg()
    await h.engine._process(msg)
    assert h.events == ["nak"]
    assert msg.nak_delays == [5.0]
    assert h.redis.store[_KEY] == b"other"


async def test_held_claim_on_the_final_delivery_reports_failed() -> None:
    h = Harness(max_deliver=3)
    await h.redis.set(_KEY, b"other", px=4000)
    await h.engine._process(h.msg(num_delivered=3))
    assert h.events == ["reported", "ack"]
    assert h.stub.results[0].status == "failed"
    assert "redelivery limit" in h.stub.results[0].error
    assert h.redis.store[_KEY] == b"other"


async def test_done_claim_is_acked_without_running() -> None:
    h = Harness()
    await h.redis.set(_KEY, b"done", px=4000)
    await h.engine._process(h.msg())
    assert h.events == ["ack"]
    assert h.runs == 0


async def test_undecodable_message_is_terminated() -> None:
    h = Harness()
    await h.engine._process(FakeMsg(b"\xff\xff\xff", h.events))  # type: ignore[arg-type]
    assert h.events == ["term"]


async def test_cancel_naks_and_releases_without_reporting() -> None:
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.Event().wait()

    h = Harness(forever)
    msg = h.msg()
    task = asyncio.create_task(h.engine._process(msg))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert h.events == ["handler", "nak"]
    assert msg.nak_delays == [None]
    assert _KEY not in h.redis.store


class _ConsumerJS:
    """Records the consumer the engine creates; *existing* maps name to consumer info."""

    def __init__(self, existing: dict[str, Any], msgs: list[FakeMsg] | None = None) -> None:
        self.existing = existing
        self.created: list[Any] = []
        self.msgs = msgs or []
        self.batches: list[int] = []

    async def consumer_info(self, stream: str, name: str) -> Any:
        if name not in self.existing:
            raise NotFoundError
        return self.existing[name]

    async def add_consumer(self, stream: str, config: Any) -> Any:
        self.created.append(config)
        return SimpleNamespace(config=config)

    async def pull_subscribe_bind(self, **_: Any) -> _ConsumerJS:
        return self

    async def fetch(self, batch: int, **_: Any) -> list[FakeMsg]:
        self.batches.append(batch)
        if self.msgs:
            return [self.msgs.pop(0)]
        await asyncio.sleep(0.01)
        raise TimeoutError


def _existing(ack_wait: float = 30.0, max_deliver: int = 5) -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(ack_wait=ack_wait, max_deliver=max_deliver))


async def test_run_bounds_concurrency_reports_in_flight_and_naks_on_exit() -> None:
    started: list[None] = []

    async def forever() -> None:
        started.append(None)
        await asyncio.Event().wait()

    h = Harness(forever, max_concurrency=2)
    msgs = []
    for i in range(3):
        envelope = types_pb2.TaskEnvelope(task_id=f"t{i}", workflow_name="wf")
        msgs.append(FakeMsg(envelope.SerializeToString(), h.events))
    js = _ConsumerJS({"worker-research-pull": _existing()}, msgs)
    h.engine._js = js  # type: ignore[assignment]
    run = asyncio.create_task(h.engine.run())
    await asyncio.sleep(0.2)

    request = h.engine._heartbeat_request()
    assert (request.in_flight, request.capacity) == (2, 2)
    assert len(started) == 2
    assert js.batches == [1, 1]

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert h.events.count("nak") == 2
    assert "reported" not in h.events
    assert h.engine._heartbeat_request().in_flight == 0


@pytest.mark.parametrize(
    ("existing", "policy", "start"),
    [
        ({}, DeliverPolicy.ALL, None),
        (
            {"worker-research": SimpleNamespace(ack_floor=SimpleNamespace(stream_seq=41))},
            DeliverPolicy.BY_START_SEQUENCE,
            42,
        ),
    ],
)
async def test_new_consumer_resumes_after_the_legacy_ack_floor(
    existing: dict[str, Any], policy: DeliverPolicy, start: int | None
) -> None:
    h = Harness(ack_wait_s=12, max_deliver=7)
    js = _ConsumerJS(existing)
    h.engine._js = js  # type: ignore[assignment]
    assert await h.engine._ensure_consumer() == "worker-research-pull"
    (config,) = js.created
    assert (config.deliver_policy, config.opt_start_seq) == (policy, start)
    assert (config.ack_wait, config.max_deliver) == (12, 7)
    assert config.filter_subject == "helix.tasks.dispatch.research"


async def test_existing_consumer_settings_win() -> None:
    h = Harness(ack_wait_s=30, max_deliver=5)
    js = _ConsumerJS({"worker-research-pull": _existing(ack_wait=9.0, max_deliver=2)})
    h.engine._js = js  # type: ignore[assignment]
    await h.engine._ensure_consumer()
    assert js.created == []
    assert (h.engine._ack_wait_s, h.engine._max_deliver) == (9.0, 2)
