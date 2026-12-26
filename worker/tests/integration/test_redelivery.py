"""Task delivery against real NATS, including a lease recovery case with real Postgres.

Needs ``nats-server -js`` at NATS_URL (default nats://localhost:4222); REDIS_URL is
optional. Skipped unless HELIX_NATS_INTEGRATION=1.

For the lease recovery case, also set HELIX_LEASES_INTEGRATION=1 and run an
orchestrator on the same NATS broker with HELIX_TASK_LEASES=enforce.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import grpc
import httpx
import nats
import pytest
from nats.js.errors import NotFoundError

from helix.runtime.remote_engine import RemoteEngine
from helix.tools.redis_conn import get_redis
from helix.v1 import orchestrator_pb2, orchestrator_pb2_grpc, types_pb2

pytestmark = pytest.mark.skipif(
    not os.environ.get("HELIX_NATS_INTEGRATION"),
    reason="set HELIX_NATS_INTEGRATION=1 to run NATS integration tests",
)

NATS_URL = os.environ.get("NATS_URL", "nats://localhost:4222")
STREAM = "HELIX_TASKS"
_WORKER = Path(__file__).with_name("_redelivery_worker.py")


class FakeOrchestrator(orchestrator_pb2_grpc.OrchestratorServicer):
    def __init__(self) -> None:
        self.url = ""
        self.workers = 0
        self.fail_reports = 0
        self.checkpoints: list[str] = []
        self.results: list[types_pb2.TaskResult] = []

    async def RegisterWorker(self, request: Any, context: Any) -> Any:
        self.workers += 1
        return orchestrator_pb2.RegisterWorkerResponse(worker_id=f"worker-{self.workers}")

    async def Heartbeat(self, request_iterator: Any, context: Any) -> Any:
        async for _ in request_iterator:
            yield orchestrator_pb2.HeartbeatResponse(drain=False)

    async def Checkpoint(self, request: Any, context: Any) -> Any:
        self.checkpoints.append(request.state.decode())
        return orchestrator_pb2.CheckpointResponse()

    async def CompleteTask(self, request: Any, context: Any) -> Any:
        if self.fail_reports:
            self.fail_reports -= 1
            await context.abort(grpc.StatusCode.UNAVAILABLE, "injected")
        done = any(r.task_id == request.result.task_id for r in self.results)
        self.results.append(request.result)
        return orchestrator_pb2.CompleteTaskResponse(
            disposition="superseded" if done else "accepted"
        )


@pytest.fixture
async def orchestrator() -> AsyncIterator[FakeOrchestrator]:
    fake = FakeOrchestrator()
    server = grpc.aio.server()
    orchestrator_pb2_grpc.add_OrchestratorServicer_to_server(fake, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    fake.url = f"grpc://127.0.0.1:{port}"
    yield fake
    await server.stop(grace=0)


@pytest.fixture
async def js() -> AsyncIterator[Any]:
    nc = await nats.connect(NATS_URL)
    context = nc.jetstream()
    # Same stream as internal/dispatch/nats.go; the orchestrator creates it in production.
    try:
        try:
            await context.stream_info(STREAM)
        except NotFoundError:
            await context.add_stream(name=STREAM, subjects=["helix.tasks.dispatch.*"])
        yield context
    finally:
        await nc.close()


@pytest.fixture
def pool() -> str:
    return f"it{uuid.uuid4().hex[:10]}"


async def _publish(js: Any, pool: str) -> str:
    task_id = uuid.uuid4().hex
    envelope = types_pb2.TaskEnvelope(
        task_id=task_id, run_id="run", workflow_name="wf", attempt_number=1
    )
    await js.publish(f"helix.tasks.dispatch.{pool}", envelope.SerializeToString())
    return task_id


async def _until(condition: Callable[[], bool], limit_s: float = 30) -> None:
    deadline = time.monotonic() + limit_s
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)


async def _assert_drained(js: Any, pool: str) -> None:
    deadline = time.monotonic() + 10
    while True:
        info = await js.consumer_info(STREAM, f"worker-{pool}-pull")
        if (info.num_ack_pending, info.num_pending) == (0, 0):
            return
        assert time.monotonic() < deadline, f"not drained: {info}"
        await asyncio.sleep(0.1)


@asynccontextmanager
async def _engine(
    url: str, pool: str, handler: Callable[[], Awaitable[Any]], **kwargs: Any
) -> AsyncIterator[RemoteEngine]:
    async with RemoteEngine(
        orchestrator_url=url, nats_url=NATS_URL, pool=pool, ack_wait_s=3, **kwargs
    ) as engine:

        async def workflow() -> Any:
            return await handler()

        engine.register_workflow("wf", workflow)
        run = asyncio.create_task(engine.run())
        try:
            yield engine
        finally:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)


def _spawn(
    url: str, pool: str, mode: str, log: Path, *extra: str, leases: bool = False
) -> subprocess.Popen[bytes]:
    worker_dir = str(_WORKER.parents[2])
    with log.open("wb") as out:
        return subprocess.Popen(
            [sys.executable, str(_WORKER), url, pool, mode, *extra],
            env={
                **os.environ,
                "PYTHONPATH": worker_dir,
                "HELIX_WORKER_TASK_LEASES": "1" if leases else "",
            },
            cwd=worker_dir,
            stdout=out,
            stderr=subprocess.STDOUT,
        )


async def test_task_of_a_killed_worker_is_redelivered(
    orchestrator: FakeOrchestrator, js: Any, pool: str, tmp_path: Path
) -> None:
    logs = [tmp_path / "a.log", tmp_path / "b.log"]
    procs = [_spawn(orchestrator.url, pool, "slow", logs[0])]
    try:
        task_id = await _publish(js, pool)
        await _until(lambda: bool(orchestrator.checkpoints), limit_s=60)
        await asyncio.sleep(1.5)  # past one in_progress tick (ack_wait / 3)
        procs[0].kill()
        procs[0].wait()
        assert orchestrator.results == []

        procs.append(_spawn(orchestrator.url, pool, "fast", logs[1]))
        await _until(lambda: bool(orchestrator.results), limit_s=60)
        await _assert_drained(js, pool)
        (result,) = orchestrator.results
        assert (result.task_id, result.status, result.worker_id) == (
            task_id,
            "succeeded",
            "worker-2",
        )
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
        for log in logs:
            if log.exists():
                sys.stdout.write(log.read_text(errors="replace"))


@pytest.mark.skipif(
    not os.environ.get("HELIX_LEASES_INTEGRATION"), reason="needs an enforce server"
)
async def test_a_killed_worker_loses_its_lease(pool: str, tmp_path: Path) -> None:
    grpc_url = os.environ.get("ORCHESTRATOR_GRPC", "127.0.0.1:50051").removeprefix("grpc://")
    http_url = os.environ.get("ORCHESTRATOR_HTTP", "http://127.0.0.1:8080")
    logs = [tmp_path / "lease-owner.log", tmp_path / "lease-retry.log"]
    procs: list[subprocess.Popen[bytes]] = []
    try:
        async with httpx.AsyncClient(
            base_url=http_url,
            headers={"Authorization": f"Bearer {os.environ.get('HELIX_API_TOKEN', 'dev-token')}"},
        ) as http:
            procs.append(_spawn(grpc_url, pool, "slow", logs[0], "", "3", pool, leases=True))
            response = await http.post("/api/v1/runs", json={"workflow_name": pool, "input": {}})
            assert response.status_code == 201, response.text
            run_id = response.json()["id"]

            def owner_started() -> bool:
                return logs[0].exists() and "slow handler started" in logs[0].read_text()

            await _until(owner_started, limit_s=60)
            worker = re.search(r"registered worker ([0-9a-f-]{36})", logs[0].read_text())
            assert worker is not None
            run = (await http.get(f"/api/v1/runs/{run_id}")).json()
            [task] = run["tasks"]
            assert task["status"] == "running"
            procs[0].kill()
            procs[0].wait()
            procs.append(_spawn(grpc_url, pool, "fast", logs[1], "", "3", pool, leases=True))

            deadline = (
                time.monotonic() + 90
            )  # one lease (30 s), one sweep tick (10 s), then attempt 2
            while run["status"] in ("pending", "running"):
                assert time.monotonic() < deadline, "lease recovery timed out"
                await asyncio.sleep(0.25)
                run = (await http.get(f"/api/v1/runs/{run_id}")).json()
            assert run["status"] == "succeeded"
            assert run["tasks"][0]["attempts"] == 2

        async with grpc.aio.insecure_channel(grpc_url) as channel:
            stub = orchestrator_pb2_grpc.OrchestratorStub(channel)
            response = await stub.CompleteTask(
                orchestrator_pb2.CompleteTaskRequest(
                    result=types_pb2.TaskResult(
                        task_id=task["id"],
                        attempt_number=1,
                        worker_id=worker.group(1),
                        status="succeeded",
                        output_json=b"{}",
                    )
                ),
                timeout=5,
            )
            assert response.disposition == "superseded"
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        for log in logs:
            if log.exists():
                sys.stdout.write(log.read_text(errors="replace"))


async def test_at_most_once_task_of_a_killed_worker_is_not_redelivered(
    orchestrator: FakeOrchestrator, js: Any, pool: str, tmp_path: Path
) -> None:
    logs = [tmp_path / "a.log", tmp_path / "b.log"]
    procs = [_spawn(orchestrator.url, pool, "slow", logs[0], "once")]
    try:
        await _publish(js, pool)
        await _until(lambda: bool(orchestrator.checkpoints), limit_s=60)
        procs[0].kill()
        procs[0].wait()

        procs.append(_spawn(orchestrator.url, pool, "fast", logs[1], "once"))
        await _until(lambda: orchestrator.workers == 2, limit_s=60)
        await asyncio.sleep(5)  # past ack_wait, when an unacked message would return
        sentinel = await _publish(js, pool)
        await _until(lambda: bool(orchestrator.results), limit_s=60)
        await _assert_drained(js, pool)
        assert [r.task_id for r in orchestrator.results] == [sentinel]
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
        for log in logs:
            if log.exists():
                sys.stdout.write(log.read_text(errors="replace"))


@pytest.mark.skipif(sys.platform == "win32", reason="needs a real SIGTERM")
async def test_graceful_restart_with_a_free_slot_redelivers_at_once(
    orchestrator: FakeOrchestrator, js: Any, pool: str, tmp_path: Path
) -> None:
    """SIGTERM while the worker's own fetch is waiting: its nak must not feed that fetch."""
    consumer = f"worker-{pool}-pull"
    procs: list[subprocess.Popen[bytes]] = []
    logs: list[Path] = []

    def start(mode: str) -> subprocess.Popen[bytes]:
        logs.append(tmp_path / f"{len(logs)}.log")
        # ack_wait is far above every limit here, so only the shutdown nak can redeliver in time.
        procs.append(_spawn(orchestrator.url, pool, mode, logs[-1], "", "30"))
        return procs[-1]

    async def deliveries() -> int:
        info = await js.consumer_info(STREAM, consumer)
        return int(info.delivered.consumer_seq)

    try:
        proc = start("slow")
        task_id = await _publish(js, pool)
        for restart in (1, 2, 3):  # one delivery each leaves two of the five
            await _until(lambda n=restart: len(orchestrator.checkpoints) == n, limit_s=20)
            await asyncio.sleep(0.5)  # the free slots are fetching again
            assert (await js.consumer_info(STREAM, consumer)).num_waiting >= 1
            proc.send_signal(signal.SIGTERM)
            await _until(lambda p=proc: p.poll() is not None)
            await asyncio.sleep(0.5)  # the server has handled the nak
            assert await deliveries() == restart, "redelivered to the worker that was exiting"
            proc = start("slow" if restart < 3 else "fast")

        await _until(lambda: bool(orchestrator.results), limit_s=20)
        await _assert_drained(js, pool)
        assert await deliveries() == 4
        assert [(r.task_id, r.status) for r in orchestrator.results] == [(task_id, "succeeded")]
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
        for log in logs:
            if log.exists():
                sys.stdout.write(log.read_text(errors="replace"))


async def test_failed_report_is_retried_without_rerunning(
    orchestrator: FakeOrchestrator, js: Any, pool: str
) -> None:
    orchestrator.fail_reports = 2
    runs: list[None] = []

    async def handler() -> dict[str, str]:
        runs.append(None)
        return {}

    redis = get_redis(os.environ.get("REDIS_URL"))
    async with _engine(orchestrator.url, pool, handler, redis=redis, report_retry_delays=(0.2,)):
        task_id = await _publish(js, pool)
        await _until(lambda: bool(orchestrator.results))
        await _assert_drained(js, pool)
    assert [(r.task_id, r.status) for r in orchestrator.results] == [(task_id, "succeeded")]
    assert len(runs) == 1


@pytest.mark.skipif(not os.environ.get("REDIS_URL"), reason="needs REDIS_URL")
async def test_claim_held_elsewhere_delays_the_run_until_it_expires(
    orchestrator: FakeOrchestrator, js: Any, pool: str
) -> None:
    redis = get_redis(os.environ["REDIS_URL"])
    assert redis is not None
    task_id = uuid.uuid4().hex
    await redis.set(f"helix:task:{task_id}:1", b"dead-worker", px=3000)
    envelope = types_pb2.TaskEnvelope(task_id=task_id, workflow_name="wf", attempt_number=1)

    async def handler() -> dict[str, str]:
        return {}

    async with _engine(orchestrator.url, pool, handler, redis=redis):
        start = time.monotonic()
        await js.publish(f"helix.tasks.dispatch.{pool}", envelope.SerializeToString())
        await _until(lambda: bool(orchestrator.results))
        assert time.monotonic() - start >= 3
        await _assert_drained(js, pool)
    assert [r.status for r in orchestrator.results] == ["succeeded"]


async def test_upgrade_resumes_after_the_legacy_push_consumer(
    orchestrator: FakeOrchestrator, js: Any, pool: str
) -> None:
    legacy = await js.subscribe(f"helix.tasks.dispatch.{pool}", durable=f"worker-{pool}")
    await _publish(js, pool)
    await (await legacy.next_msg(timeout=5)).ack_sync()
    await legacy.unsubscribe()
    unconsumed = await _publish(js, pool)

    async def handler() -> dict[str, str]:
        return {}

    async with _engine(orchestrator.url, pool, handler):
        await _until(lambda: bool(orchestrator.results))
        await _assert_drained(js, pool)
    assert [r.task_id for r in orchestrator.results] == [unconsumed]
    with pytest.raises(NotFoundError):
        await js.consumer_info(STREAM, f"worker-{pool}")
