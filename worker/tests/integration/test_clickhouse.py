"""Integration tests for the ClickHouse miner path.

Skipped unless HELIX_INTEGRATION=1. These tests exercise mine_from_clickhouse
end-to-end against a real ClickHouse instance seeded with the rows the collector
writes for a production deep_research run: the workflow span (carrying the
question) in ``spans`` and its retrievals in ``retrievals``, sharing a trace_id.

    HELIX_INTEGRATION=1 \
    CLICKHOUSE_HTTP_URL=http://helix:helix@localhost:8123 \
    python -m pytest tests/integration/test_clickhouse.py -v
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from helix.rag.miner.miner import mine_from_clickhouse

pytestmark = pytest.mark.skipif(
    not os.environ.get("HELIX_INTEGRATION"),
    reason="integration test; set HELIX_INTEGRATION=1 with CLICKHOUSE_HTTP_URL set",
)

CH_HTTP_URL = os.environ.get("CLICKHOUSE_HTTP_URL", "http://localhost:8123")


def _insert(table: str, row: dict[str, Any]) -> None:
    resp = httpx.post(
        CH_HTTP_URL, content=f"INSERT INTO {table} FORMAT JSONEachRow {json.dumps(row)}".encode()
    )
    resp.raise_for_status()


def seed_trace(
    question: str,
    retrieved: list[str] | None,
    *,
    workflow: str = "deep_research",
    status: str = "ok",
) -> str:
    """Write one run's workflow span and a retrieval of ``retrieved`` (None: no retrieval row).

    Returns the run's trace_id.
    """
    trace_id, run_id = uuid.uuid4().hex, str(uuid.uuid4())
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    _insert(
        "spans",
        {
            "trace_id": trace_id,
            "span_id": uuid.uuid4().hex[:16],
            "run_id": run_id,
            "name": workflow,
            "kind": "workflow",
            "start_time": now,
            "end_time": now,
            "status": status,
            "service_name": "helix-worker",
            "attributes": {"run_id": run_id, "question": question},
        },
    )
    if retrieved is None:
        return trace_id
    _insert(
        "retrievals",
        {
            "trace_id": trace_id,
            "span_id": uuid.uuid4().hex[:16],
            "run_id": run_id,
            "query": question,
            "retriever": "hybrid+reranked",
            "top_k": 10,
            "results": [
                {"passage_id": doc, "score": 0.9 - i / 10, "rank": i + 1}
                for i, doc in enumerate(retrieved)
            ],
            "start_time": now,
            "duration_ms": 5,
        },
    )
    return trace_id


def delete_traces(trace_ids: list[str]) -> None:
    """Drop seeded runs so they are not mined by later jobs on the same stack."""
    ids = ", ".join(f"'{t}'" for t in trace_ids)  # uuid4 hex: nothing to escape
    for table in ("spans", "retrievals"):
        resp = httpx.post(
            CH_HTTP_URL,
            content=f"ALTER TABLE {table} DELETE WHERE trace_id IN ({ids})".encode(),
            params={"mutations_sync": "1"},
        )
        resp.raise_for_status()


def _row(question: str, gold: str) -> dict[str, Any]:
    return {
        "id": f"ex-{uuid.uuid4().hex[:8]}",
        "input": {"question": question},
        "expected_output": {"supporting_facts": [{"doc_id": gold, "sent": 0}]},
    }


async def test_mine_from_clickhouse_returns_failures() -> None:
    """A production run whose retrieval missed the gold doc is mined."""
    question = f"What is the capital of France? {uuid.uuid4().hex}"
    seed_trace(question, ["doc-paris", "doc-london"])

    cases = await mine_from_clickhouse(
        train_dataset=[_row(question, "doc-berlin")],
        corpus={"doc-berlin": "Berlin.", "doc-paris": "Paris."},
        ch_http_url=CH_HTTP_URL,
    )

    assert [(c.query, c.gold_doc_id) for c in cases] == [(question, "doc-berlin")]
    assert cases[0].hard_negatives == ["doc-paris", "doc-london"]


async def test_mine_from_clickhouse_no_failure_when_gold_retrieved() -> None:
    question = f"What is the capital of France? {uuid.uuid4().hex}"
    seed_trace(question, ["doc-paris", "doc-london"])

    cases = await mine_from_clickhouse(
        train_dataset=[_row(question, "doc-paris")], corpus={}, ch_http_url=CH_HTTP_URL
    )

    assert cases == []


async def test_mine_from_clickhouse_skips_finetune_canary_retrievals() -> None:
    """A finetune job's canary retrievals sit in its own trace, under no deep_research span."""
    question = f"Canary question {uuid.uuid4().hex}"
    seed_trace(question, ["doc-wrong"], workflow="finetune_job")

    cases = await mine_from_clickhouse(
        train_dataset=[_row(question, "doc-gold")], corpus={}, ch_http_url=CH_HTTP_URL
    )

    assert cases == []


async def test_a_failed_newest_run_does_not_decide_a_miss() -> None:
    """A run that errored partway has partial retrievals; the last good run decides."""
    question = f"Two-hop question {uuid.uuid4().hex}"
    seed_trace(question, ["doc-a", "doc-b"])
    seed_trace(question, ["doc-a"], status="error")
    row = _row(question, "doc-a")
    row["expected_output"]["supporting_facts"].append({"doc_id": "doc-b", "sent": 0})

    cases = await mine_from_clickhouse(train_dataset=[row], corpus={}, ch_http_url=CH_HTTP_URL)

    assert cases == []


async def test_a_newest_run_without_retrievals_falls_back_to_an_older_run() -> None:
    question = f"Retrieval-less run {uuid.uuid4().hex}"
    seed_trace(question, ["doc-wrong"])
    seed_trace(question, None)

    cases = await mine_from_clickhouse(
        train_dataset=[_row(question, "doc-gold")], corpus={}, ch_http_url=CH_HTTP_URL
    )

    assert [c.gold_doc_id for c in cases] == ["doc-gold"]


async def test_the_limit_counts_questions_not_runs(caplog: pytest.LogCaptureFixture) -> None:
    """Repeat runs of one newer question take one slot of the limit, and hitting it logs."""
    question = f"Train question {uuid.uuid4().hex}"
    seed_trace(question, ["doc-wrong"])
    other = f"Unrelated production question {uuid.uuid4().hex}"
    for _ in range(3):
        seed_trace(other, ["doc-x"])

    cases = await mine_from_clickhouse(
        train_dataset=[_row(question, "doc-gold")], corpus={}, ch_http_url=CH_HTTP_URL, limit=2
    )

    assert [c.gold_doc_id for c in cases] == ["doc-gold"]
    assert "hit limit=2 questions" in caplog.text
