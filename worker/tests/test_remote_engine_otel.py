"""A task's spans form one trace under the run's trace_id, linked to its run and task."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import helix.otel as otel_module
from helix.rag.retriever import _emit_retrieval_otel
from helix.runtime.remote_engine import RemoteEngine
from helix.tools.litellm_adapter import _emit_llm_call_otel
from helix.v1 import types_pb2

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
    await _engine(_workflow)._handle_envelope(_envelope(_TRACE_ID))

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


async def test_non_w3c_trace_id_still_nests_in_a_fresh_trace(spans: InMemorySpanExporter) -> None:
    await _engine(_workflow)._handle_envelope(_envelope("legacy-trace-id"))

    finished = spans.get_finished_spans()
    (root,) = [s for s in finished if s.name == "deep_research"]
    assert root.parent is None
    assert {s.context.trace_id for s in finished} == {root.context.trace_id}
