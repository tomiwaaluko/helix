"""A task's spans form one trace under the run's trace_id, linked to its run and task."""

from __future__ import annotations

import asyncio
import json
import signal
import threading
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import helix.otel as otel_module
from helix.rag.promotion.promote import GateConfig
from helix.rag.retriever import _emit_retrieval_otel
from helix.runtime.context import TaskMeta, current_task_meta
from helix.runtime.remote_engine import RemoteEngine
from helix.tools.litellm_adapter import _emit_llm_call_otel
from helix.v1 import types_pb2
from helix.worker.__main__ import _run

_TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    otel_module._configured = True
    # A local provider, not the process-global one, which can only be set once.
    with patch(
        "opentelemetry.trace.get_tracer", side_effect=lambda name, *_: provider.get_tracer(name)
    ):
        yield exporter
    otel_module._configured = False


def _engine(handler: Any) -> RemoteEngine:
    engine = RemoteEngine(orchestrator_url="grpc://x:1", nats_url="nats://x:1", pool="research")
    engine._worker_id = "worker-1"
    engine._stub = AsyncMock()
    engine.register_workflow("deep_research", handler)
    return engine


def _envelope(trace_id: str) -> types_pb2.TaskEnvelope:
    return types_pb2.TaskEnvelope(
        task_id="task-1",
        run_id="run-1",
        workflow_name="deep_research",
        input_json=json.dumps({"question": "why is the sky blue?"}).encode(),
        attempt_number=2,
        trace_id=trace_id,
    )


async def _workflow(question: str) -> dict[str, str]:
    async def retrieve(q: str) -> None:
        _emit_retrieval_otel({"query": q, "retriever": "hybrid", "top_k": 10, "results": []})

    await asyncio.gather(retrieve("a"), retrieve("b"))
    _emit_llm_call_otel({"model": "ollama/llama3", "prompt_tokens": 1, "completion_tokens": 1})
    return {"answer": question}


async def test_task_spans_share_the_run_trace_and_nest_under_the_workflow(
    spans: InMemorySpanExporter,
) -> None:
    engine = _engine(_workflow)
    await engine._handle_envelope(_envelope(_TRACE_ID), "worker-1")

    finished = spans.get_finished_spans()
    by_name: dict[str, list[Any]] = {}
    for s in finished:
        by_name.setdefault(s.name, []).append(s)
    assert sorted(by_name) == ["deep_research", "llm_call", "retrieve"]
    assert len(by_name["retrieve"]) == 2

    (root,) = by_name["deep_research"]
    assert {s.context.trace_id for s in finished} == {int(_TRACE_ID, 16)}
    assert root.parent is not None and root.parent.is_remote
    assert root.attributes["question"] == "why is the sky blue?"
    for child in by_name["retrieve"] + by_name["llm_call"]:
        assert child.parent is not None and child.parent.span_id == root.context.span_id
    for s in finished:
        assert s.attributes is not None
        assert s.attributes["run_id"] == "run-1"
        assert s.attributes["task_id"] == "task-1"
        assert s.attributes["worker_id"] == "worker-1"
        assert s.attributes["attempt_number"] == "2"
    result = engine._stub.CompleteTask.call_args.args[0].result  # type: ignore[attr-defined]
    assert result.span_id == format(root.context.span_id, "016x")


async def test_non_w3c_trace_id_still_nests_in_a_fresh_trace(spans: InMemorySpanExporter) -> None:
    await _engine(_workflow)._handle_envelope(_envelope("legacy-trace-id"), "worker-1")

    finished = spans.get_finished_spans()
    (root,) = [s for s in finished if s.name == "deep_research"]
    assert root.parent is None
    assert {s.context.trace_id for s in finished} == {root.context.trace_id}


async def test_failing_task_marks_its_span_and_restores_the_context(
    spans: InMemorySpanExporter,
) -> None:
    from opentelemetry import trace

    async def _boom(question: str) -> None:
        raise RuntimeError("boom")

    await _engine(_boom)._handle_envelope(_envelope(_TRACE_ID), "worker-1")

    (root,) = spans.get_finished_spans()
    assert root.status.status_code == trace.StatusCode.ERROR
    assert trace.get_current_span() is trace.INVALID_SPAN
    assert current_task_meta.get() == TaskMeta()


class _Stop(Exception):
    pass


async def test_worker_start_configures_otel_and_flushes_on_sigterm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "collector:4317")
    previous = signal.getsignal(signal.SIGTERM)
    try:
        with (
            patch("helix.worker.__main__.configure_otel") as configure,
            patch("helix.worker.__main__.get_redis", side_effect=_Stop),
            pytest.raises(_Stop),
        ):
            await _run(
                orchestrator="grpc://x:1",
                nats_url="nats://x:1",
                pool="deep_research",
                qdrant_url="http://x:1",
                qdrant_path=None,
                collection="corpus.active",
                top_k=10,
                model=None,
                data=MagicMock(),
                gate=GateConfig(),
            )
        assert signal.getsignal(signal.SIGTERM) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGTERM, previous)
    configure.assert_called_once_with("collector:4317")


def test_exit_flush_gives_up_when_the_collector_hangs() -> None:
    hung = threading.Event()
    provider = MagicMock()
    provider.shutdown.side_effect = lambda: hung.wait(10)

    start = time.monotonic()
    otel_module._shutdown_bounded(provider, timeout_s=0.1)
    hung.set()

    assert time.monotonic() - start < 2
    provider.shutdown.assert_called_once()
