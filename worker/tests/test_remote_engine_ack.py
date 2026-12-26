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

from helix.runtime.idempotency import Idempotency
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

    async def ack_sync(self, **_: Any) -> None:
        self.events.append("ack_sync")

    async def nak(self, delay: float | None = None) -> None:
        self.events.append("nak")
        self.nak_delays.append(delay)

    async def term(self) -> None:
        self.events.append("term")

    async def in_progress(self) -> None:
        self.events.append("in_progress")


class FakeStub:
    def __init__(self, events: list[str], *, errors: list[grpc.StatusCode] | None = None) -> None:
        self.events = events
        self.errors = list(errors or [])
        self.attempts: list[types_pb2.TaskResult] = []
        self.results: list[types_pb2.TaskResult] = []
        self.claims: list[orchestrator_pb2.ClaimTaskRequest] = []
        self.claim_errors: list[grpc.StatusCode] = []  # raised first, one per call
        self.lease_disposition: str | grpc.StatusCode = grpc.StatusCode.UNIMPLEMENTED
        self.registrations = 0
        self.checkpoints: list[orchestrator_pb2.CheckpointRequest] = []

    async def RegisterWorker(
        self, request: orchestrator_pb2.RegisterWorkerRequest, **_: Any
    ) -> orchestrator_pb2.RegisterWorkerResponse:
        await asyncio.sleep(0)  # let a concurrent caller reach the registration lock
        self.registrations += 1
        return orchestrator_pb2.RegisterWorkerResponse(worker_id=f"worker-{self.registrations + 1}")

    async def Checkpoint(
        self, request: orchestrator_pb2.CheckpointRequest, **_: Any
    ) -> orchestrator_pb2.CheckpointResponse:
        self.checkpoints.append(request)
        return orchestrator_pb2.CheckpointResponse()

    async def ClaimTask(
        self, request: orchestrator_pb2.ClaimTaskRequest, **_: Any
    ) -> orchestrator_pb2.ClaimTaskResponse:
        self.claims.append(request)
        code = self.claim_errors.pop(0) if self.claim_errors else self.lease_disposition
        if isinstance(code, grpc.StatusCode):
            raise grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata())
        return orchestrator_pb2.ClaimTaskResponse(disposition=code, lease_seconds=30)

    async def CompleteTask(
        self, request: orchestrator_pb2.CompleteTaskRequest, **_: Any
    ) -> orchestrator_pb2.CompleteTaskResponse:
        attempt = types_pb2.TaskResult()
        attempt.CopyFrom(request.result)
        self.attempts.append(attempt)
        if self.errors:
            self.events.append("report_error")
            raise grpc.aio.AioRpcError(self.errors.pop(0), grpc.aio.Metadata(), grpc.aio.Metadata())
        self.events.append("reported")
        self.results.append(request.result)
        return orchestrator_pb2.CompleteTaskResponse(disposition="accepted")

    async def Heartbeat(self, requests: Any) -> Any:
        async for _ in requests:
            yield orchestrator_pb2.HeartbeatResponse()


class Harness:
    def __init__(
        self,
        handler: Any = None,
        *,
        errors: list[grpc.StatusCode] | None = None,
        at_most_once: bool = False,
        **kwargs: Any,
    ) -> None:
        self.events: list[str] = []
        self.runs = 0
        self.redis = FakeRedis()
        self.stub = FakeStub(self.events, errors=errors)
        kwargs.setdefault("report_retry_delays", (0,))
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

        self.engine.register_workflow("wf", run, at_most_once=at_most_once)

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
    assert not h.stub.claims  # task leases are opt-in


@pytest.mark.parametrize(
    ("disposition", "settlement"),
    [("held", "nak"), ("superseded", "ack"), (grpc.StatusCode.UNAVAILABLE, "nak")],
)
async def test_lease_rejections_skip_the_handler(
    disposition: str | grpc.StatusCode, settlement: str
) -> None:
    h = Harness(at_most_once=True, task_leases=True, claim_retry_delays=())
    h.stub.lease_disposition = disposition
    msg = h.msg()
    await h.engine._process(msg)
    assert h.events == [settlement]
    assert not h.redis.store
    assert not h.stub.results
    if disposition == "held":
        assert msg.nak_delays == [30]


async def test_leased_attempt_survives_duplicate_delivery_and_reports_refs_in_heartbeat() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler() -> dict[str, str]:
        started.set()
        await release.wait()
        return {"answer": "ok"}

    h = Harness(handler, at_most_once=True, task_leases=True)
    h.stub.lease_disposition = "granted"
    delivery = asyncio.create_task(h.engine._process(h.msg()))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        claim = h.stub.claims[0]
        assert (claim.task_id, claim.attempt_number, claim.worker_id) == ("task-1", 1, "worker-1")
        assert list(h.engine._heartbeat_request().in_flight_tasks) == [
            types_pb2.TaskRef(task_id="task-1", attempt_number=1)
        ]
        await h.engine._process(h.msg())
        assert h.runs == 1 and len(h.stub.claims) == 1
        assert h.events == ["handler", "nak"]
    finally:
        release.set()
        await delivery
    assert h.events == ["handler", "nak", "reported", "ack"]
    assert not h.engine._heartbeat_request().in_flight_tasks
    assert not h.redis.store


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


@pytest.mark.parametrize(
    "code",
    ["UNAVAILABLE", "DEADLINE_EXCEEDED", "UNAUTHENTICATED", "PERMISSION_DENIED"]
    + ["INTERNAL", "UNKNOWN", "ABORTED", "CANCELLED"],
)
async def test_a_long_outage_is_retried_until_the_good_result_is_stored(code: str) -> None:
    # INTERNAL is what an orchestrator from before the status mapping answers while its
    # database is down, so it must never cost the result either.
    h = Harness(errors=[grpc.StatusCode[code]] * 50)
    await h.engine._process(h.msg())
    assert h.events == ["handler", *["report_error"] * 50, "reported", "ack"]
    assert h.runs == 1
    assert h.stub.results[0].status == "succeeded"
    assert h.engine._fetch_allowed.is_set()


async def test_the_delivery_stays_in_progress_for_as_long_as_the_outage_lasts() -> None:
    h = Harness(
        errors=[grpc.StatusCode.UNAVAILABLE] * 30, report_retry_delays=(0.01,), ack_wait_s=0.09
    )
    await h.engine._process(h.msg())
    during = h.events[: h.events.index("reported")]
    assert during.count("in_progress") >= 3
    assert not {"ack", "nak", "term"} & set(during)


async def test_rejected_result_falls_back_to_a_failed_result() -> None:
    h = Harness(errors=[grpc.StatusCode.INVALID_ARGUMENT])
    await h.engine._process(h.msg())
    assert h.events == ["handler", "report_error", "reported", "ack"]
    result = h.stub.results[0]
    assert (result.status, result.output_json) == ("failed", b"{}")
    assert result.error.startswith("result rejected: ")


async def test_rejected_fallback_is_permanent() -> None:
    h = Harness(errors=[grpc.StatusCode.INVALID_ARGUMENT] * 2)
    await h.engine._process(h.msg())
    assert h.events == ["handler", "report_error", "report_error", "term"]
    assert h.redis.store[_KEY] == b"done"


async def test_outage_on_the_fallback_keeps_retrying() -> None:
    codes = [grpc.StatusCode.INVALID_ARGUMENT] + [grpc.StatusCode.UNAVAILABLE] * 8
    h = Harness(errors=codes)
    await h.engine._process(h.msg())
    assert h.events[-2:] == ["reported", "ack"]
    assert h.stub.results[0].status == "failed"


@pytest.mark.parametrize(
    "code",
    ["NOT_FOUND", "ALREADY_EXISTS", "FAILED_PRECONDITION"]
    + ["OUT_OF_RANGE", "UNIMPLEMENTED", "DATA_LOSS"],
)
async def test_permanent_report_error_terms_and_marks_done(code: str) -> None:
    h = Harness(errors=[grpc.StatusCode[code]])
    await h.engine._process(h.msg())
    assert h.events == ["handler", "report_error", "term"]
    assert h.redis.store[_KEY] == b"done"


@pytest.mark.parametrize(
    "errors",
    [["NOT_FOUND"], ["INVALID_ARGUMENT"] * 2, ["INVALID_ARGUMENT"]],
    ids=["permanent", "fallback-rejected", "fallback-accepted"],
)
async def test_lost_at_most_once_result_is_logged(
    errors: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    async def big() -> dict[str, str]:
        return {"artifact": "x" * 5000}

    h = Harness(big, at_most_once=True, errors=[grpc.StatusCode[c] for c in errors])
    await h.engine._process(h.msg())
    (line,) = [r.getMessage() for r in caplog.records if "UNREPORTED" in r.getMessage()]
    assert "task_id=task-1 attempt=1 workflow=wf status=succeeded" in line
    assert 'output_json={"artifact": "xxx' in line
    assert len(line.split("output_json=")[1]) == 4096


async def test_cancelled_at_most_once_report_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    h = Harness(
        at_most_once=True,
        errors=[grpc.StatusCode.UNAUTHENTICATED],
        report_retry_delays=(60,),
    )
    task = asyncio.create_task(h.engine._process(h.msg()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (line,) = [r.getMessage() for r in caplog.records if "UNREPORTED" in r.getMessage()]
    assert 'output_json={"answer": "ok"}' in line
    assert h.engine._fetch_allowed.is_set()


@pytest.mark.parametrize("at_most_once", [True, False])
async def test_reported_or_redeliverable_results_are_not_logged_as_lost(
    at_most_once: bool, caplog: pytest.LogCaptureFixture
) -> None:
    errors = [] if at_most_once else [grpc.StatusCode.NOT_FOUND]
    h = Harness(at_most_once=at_most_once, errors=errors)
    await h.engine._process(h.msg())
    assert "UNREPORTED" not in caplog.text


async def test_oversized_result_is_reported_as_failed() -> None:
    h = Harness(errors=[grpc.StatusCode.RESOURCE_EXHAUSTED])
    await h.engine._process(h.msg())
    assert h.events == ["handler", "report_error", "reported", "ack"]
    first, second = h.stub.attempts
    assert (second.status, second.output_json) == ("failed", b"{}")
    assert second.error == f"result too large to report ({first.ByteSize()} bytes)"


async def test_oversized_replacement_that_is_rejected_is_permanent() -> None:
    h = Harness(errors=[grpc.StatusCode.RESOURCE_EXHAUSTED] * 2)
    await h.engine._process(h.msg())
    assert h.events == ["handler", "report_error", "report_error", "term"]


async def test_report_backoff_repeats_its_last_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        slept.append(delay)
        await real_sleep(0)

    h = Harness(errors=[grpc.StatusCode.UNAVAILABLE] * 4, report_retry_delays=(0.5, 1.0))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    h.engine._ack_wait_s = 3000  # keeps the ticker's sleep out of the way
    await h.engine._process(h.msg())
    assert [d for d in slept if d != 1000] == [0.5, 1.0, 1.0, 1.0]


async def test_auth_error_pauses_fetching_until_a_report_succeeds() -> None:
    h = Harness(errors=[grpc.StatusCode.UNAUTHENTICATED], report_retry_delays=(0.05,))
    task = asyncio.create_task(h.engine._process(h.msg()))
    await asyncio.sleep(0.01)
    assert not h.engine._fetch_allowed.is_set()
    await task
    assert h.engine._fetch_allowed.is_set()


async def test_cancel_with_an_unreported_result_naks() -> None:
    h = Harness(errors=[grpc.StatusCode.UNAVAILABLE], report_retry_delays=(60,))
    msg = h.msg()
    task = asyncio.create_task(h.engine._process(msg))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert h.events == ["handler", "report_error", "nak"]
    assert _KEY not in h.redis.store


async def test_at_most_once_acks_before_the_handler_and_keeps_only_the_claim_alive() -> None:
    async def slow() -> dict[str, str]:
        h.redis.ttls[_KEY] = 1
        await asyncio.sleep(0.2)
        assert h.redis.ttls[_KEY] == 90
        return {}

    h = Harness(slow, at_most_once=True, ack_wait_s=0.09)
    await h.engine._process(h.msg())
    assert h.events == ["ack_sync", "handler", "reported"]
    assert h.stub.results[0].status == "succeeded"
    assert h.redis.store[_KEY] == b"done"


async def test_at_most_once_permanent_report_error_does_not_term() -> None:
    h = Harness(errors=[grpc.StatusCode.NOT_FOUND], at_most_once=True)
    await h.engine._process(h.msg())
    assert h.events == ["ack_sync", "handler", "report_error"]
    assert h.redis.store[_KEY] == b"done"


async def test_at_most_once_cancel_abandons_without_nak() -> None:
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.Event().wait()

    h = Harness(forever, at_most_once=True)
    task = asyncio.create_task(h.engine._process(h.msg()))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert h.events == ["ack_sync", "handler"]
    assert _KEY not in h.redis.store


async def test_at_most_once_does_not_run_when_the_ack_is_unconfirmed() -> None:
    h = Harness(at_most_once=True)
    msg = h.msg()

    async def lost(**_: Any) -> None:
        raise TimeoutError

    msg.ack_sync = lost
    await h.engine._process(msg)
    assert h.events == ["nak"]
    assert h.runs == 0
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


async def _hang(*_: Any, **__: Any) -> None:
    """A Redis call that never returns, like a read on a partitioned connection."""
    await asyncio.Event().wait()


async def test_in_progress_continues_while_the_claim_refresh_hangs() -> None:
    async def slow() -> dict[str, str]:
        h.redis.get = _hang  # type: ignore[method-assign]  # refresh() starts with a GET
        for _ in range(200):
            if h.events.count("in_progress") >= 3:
                break
            await asyncio.sleep(0.01)
        return {}

    h = Harness(slow, ack_wait_s=0.09)
    await asyncio.wait_for(h.engine._process(h.msg()), 10)
    assert h.events.count("in_progress") >= 3
    assert h.events[-2:] == ["reported", "ack"]


async def test_hung_claim_runs_unguarded_and_acks() -> None:
    h = Harness(ack_wait_s=0.09)
    h.redis.set = _hang  # type: ignore[method-assign]
    await asyncio.wait_for(h.engine._process(h.msg()), 2)
    assert [e for e in h.events if e != "in_progress"] == ["handler", "reported", "ack"]


async def test_hung_claim_completion_still_acks() -> None:
    async def ok() -> dict[str, str]:
        h.redis.set = _hang  # type: ignore[method-assign]  # the "done" marker
        return {}

    h = Harness(ok, ack_wait_s=0.09)
    await asyncio.wait_for(h.engine._process(h.msg()), 2)
    assert h.events[-2:] == ["reported", "ack"]


async def test_hung_claim_release_still_naks_on_cancel() -> None:
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.Event().wait()

    h = Harness(forever, ack_wait_s=0.09)
    task = asyncio.create_task(h.engine._process(h.msg()))
    await asyncio.wait_for(started.wait(), 5)
    h.redis.get = _hang  # type: ignore[method-assign]  # release() starts with a GET
    task.cancel()
    done, _ = await asyncio.wait([task], timeout=2)
    if not done:
        task.cancel()  # break out of the hung release before failing
        await asyncio.wait([task])
    assert done
    assert h.events[-1] == "nak"


async def test_held_claim_naks_until_it_can_have_expired() -> None:
    h = Harness()
    await h.redis.set(_KEY, b"other", px=4000)
    msg = h.msg()
    await h.engine._process(msg)
    assert h.events == ["nak"]
    assert msg.nak_delays == [5.0]
    assert h.redis.store[_KEY] == b"other"


async def test_held_claim_on_the_final_delivery_only_naks() -> None:
    h = Harness(max_deliver=3)
    await h.redis.set(_KEY, b"other", px=4000)
    msg = h.msg(num_delivered=3)
    await h.engine._process(msg)
    assert h.events == ["nak"]
    assert msg.nak_delays == [5.0]
    assert h.stub.attempts == []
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
        self.deleted: list[str] = []
        self.delete_error: Exception | None = None
        self.events: list[str] = []

    async def delete_consumer(self, stream: str, name: str) -> bool:
        if self.delete_error:
            raise self.delete_error
        if name not in self.existing:
            raise NotFoundError
        del self.existing[name]
        self.deleted.append(name)
        return True

    async def consumer_info(self, stream: str, name: str) -> Any:
        if name not in self.existing:
            raise NotFoundError
        return self.existing[name]

    async def add_consumer(self, stream: str, config: Any) -> Any:
        self.created.append(config)
        return SimpleNamespace(config=config)

    async def pull_subscribe_bind(self, **_: Any) -> _ConsumerJS:
        return self

    async def unsubscribe(self) -> None:
        self.events.append("unsubscribe")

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


class _SlowToCancelJS(_ConsumerJS):
    """A fetch that takes several loop steps to unwind, so ``run`` reaches its finally late."""

    async def fetch(self, batch: int, **_: Any) -> list[FakeMsg]:
        if self.msgs:
            return [self.msgs.pop(0)]
        try:
            await asyncio.Event().wait()
        finally:
            for _ in range(20):
                await asyncio.sleep(0)
        raise AssertionError("unreachable")


async def test_a_shutdown_nak_follows_the_unsubscribe_even_if_run_is_slow_to_cancel() -> None:
    started = asyncio.Event()

    async def forever() -> None:
        started.set()
        await asyncio.Event().wait()

    h = Harness(forever)
    js = _SlowToCancelJS({"worker-research-pull": _existing()}, [h.msg()])
    js.events = h.events
    h.engine._js = js  # type: ignore[assignment]
    run = asyncio.create_task(h.engine.run())
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.sleep(0.05)
    # asyncio.run's teardown, which SIGTERM takes, cancels every task before any of them runs.
    (delivery,) = h.engine._inflight
    delivery.cancel()
    run.cancel()
    await asyncio.gather(run, delivery, return_exceptions=True)
    assert h.events == ["handler", "unsubscribe", "nak"]


async def test_a_handler_that_raises_cancelled_does_not_stop_the_worker_pulling() -> None:
    async def cancelled() -> None:
        raise asyncio.CancelledError

    h = Harness(cancelled)
    js = _ConsumerJS({"worker-research-pull": _existing()}, [h.msg()])
    js.events = h.events
    h.engine._js = js  # type: ignore[assignment]
    run = asyncio.create_task(h.engine.run())
    await asyncio.sleep(0.1)
    assert h.events == ["handler", "nak"]
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    assert h.events == ["handler", "nak", "unsubscribe"]


async def test_a_fetch_timing_out_as_a_handler_raises_cancelled_does_not_stop_pulling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    releasing, resume, timed_out = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class TimingOutJS(_ConsumerJS):
        async def fetch(self, batch: int, **_: Any) -> list[FakeMsg]:
            if self.msgs:
                return [self.msgs.pop(0)]
            if not timed_out.is_set():
                await releasing.wait()
                try:
                    # Python 3.12's wait_for times out like this: it cancels run()'s own task.
                    async with asyncio.timeout(None) as limit:
                        limit.reschedule(asyncio.get_running_loop().time())  # cancel first,
                        resume.set()  # then the delivery, before run() handles the cancel
                        await asyncio.sleep(10)
                finally:
                    timed_out.set()
            await asyncio.sleep(10)
            raise TimeoutError

    async def cancelled() -> None:
        raise asyncio.CancelledError

    async def release(*_: Any) -> None:
        releasing.set()
        await resume.wait()

    # On the class: run() rebuilds the instance when it adopts the consumer's settings.
    monkeypatch.setattr(Idempotency, "release", release)
    h = Harness(cancelled)
    js = TimingOutJS({"worker-research-pull": _existing()}, [h.msg()])
    js.events = h.events
    h.engine._js = js  # type: ignore[assignment]
    run = asyncio.create_task(h.engine.run())
    await asyncio.wait_for(timed_out.wait(), 5)
    await asyncio.sleep(0.05)
    assert h.events == ["handler", "nak"]
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)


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


@pytest.mark.parametrize("pull_exists", [True, False])
async def test_legacy_consumer_is_deleted_once_the_pull_consumer_exists(pull_exists: bool) -> None:
    existing: dict[str, Any] = {
        "worker-research": SimpleNamespace(ack_floor=SimpleNamespace(stream_seq=1))
    }
    if pull_exists:
        existing["worker-research-pull"] = _existing()
    h = Harness()
    js = _ConsumerJS(existing)
    h.engine._js = js  # type: ignore[assignment]
    await h.engine._ensure_consumer()
    assert js.deleted == ["worker-research"]
    assert len(js.created) == (0 if pull_exists else 1)


@pytest.mark.parametrize("error", [NotFoundError(), ConnectionError("nats down")])
async def test_failing_to_delete_the_legacy_consumer_is_not_fatal(error: Exception) -> None:
    h = Harness()
    js = _ConsumerJS({"worker-research-pull": _existing()})
    js.delete_error = error
    h.engine._js = js  # type: ignore[assignment]
    assert await h.engine._ensure_consumer() == "worker-research-pull"


async def test_existing_consumer_settings_win() -> None:
    h = Harness(ack_wait_s=30, max_deliver=5)
    js = _ConsumerJS({"worker-research-pull": _existing(ack_wait=9.0, max_deliver=2)})
    h.engine._js = js  # type: ignore[assignment]
    await h.engine._ensure_consumer()
    assert js.created == []
    assert (h.engine._ack_wait_s, h.engine._max_deliver) == (9.0, 2)
