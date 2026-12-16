"""Unit tests for mine_from_clickhouse — mocks httpx, no real ClickHouse needed."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from helix.eval.harness import Example
from helix.rag.miner.miner import mine_from_clickhouse
from helix.runtime.sqlite_store import EvalResultRow

_GOLD_DOC = "wiki_gold"
_WRONG_DOC = "wiki_wrong"
_CORPUS = {_GOLD_DOC: "Gold passage text.", _WRONG_DOC: "Wrong passage text."}
_QUESTION = "Who was the first president of the United States?"

_EXAMPLE = Example(
    id="ex_001",
    input={"question": _QUESTION},
    expected_output={
        "answer": "George Washington",
        "supporting_facts": [{"doc_id": _GOLD_DOC, "sent": 0}],
    },
    metadata={},
)

_EVAL_FAIL = EvalResultRow(
    id="r1",
    eval_id="eval-1",
    example_id="ex_001",
    scorer="retrieval_recall@10",
    score=0.0,
    details=None,
    created_at="2026-06-15T00:00:00+00:00",
)


def _make_httpx_client(wf_rows: list[dict[str, Any]], ret_rows: list[dict[str, Any]]) -> Any:
    """Return a mock httpx.AsyncClient whose post() returns pre-canned JSONEachRow text."""
    call_count = 0

    async def _post(
        url: str, *, content: bytes, headers: dict[str, str], params: dict[str, str]
    ) -> MagicMock:
        nonlocal call_count
        assert params == {"output_format_json_named_tuples_as_objects": "1"}
        call_count += 1
        sql = content.decode()
        if "deep_research" in sql:
            rows = wf_rows
        else:
            rows = ret_rows
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.text = "\n".join(json.dumps(r) for r in rows)
        return resp

    client = AsyncMock()
    client.post = _post
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


async def test_mine_from_clickhouse_returns_empty_when_no_workflow_spans() -> None:
    wf_rows: list[dict[str, Any]] = []
    ret_rows: list[dict[str, Any]] = []

    mock_client = _make_httpx_client(wf_rows, ret_rows)
    with patch("helix.rag.miner.miner.httpx.AsyncClient", return_value=mock_client):
        cases = await mine_from_clickhouse(
            [_EXAMPLE],
            [_EVAL_FAIL],
            _CORPUS,
            ch_http_url="http://localhost:8123",
        )

    assert cases == []


async def test_mine_from_clickhouse_mines_failure_when_gold_missed() -> None:
    trace_id = "trace-ch-001"
    wf_rows = [{"trace_id": trace_id, "question": _QUESTION}]
    ret_rows = [
        {
            "trace_id": trace_id,
            "span_id": "sp-ret-1",
            "query": _QUESTION,
            "results": [{"passage_id": _WRONG_DOC, "score": 0.8, "rank": 1}],
        }
    ]

    mock_client = _make_httpx_client(wf_rows, ret_rows)
    with patch("helix.rag.miner.miner.httpx.AsyncClient", return_value=mock_client):
        cases = await mine_from_clickhouse(
            [_EXAMPLE],
            [_EVAL_FAIL],
            _CORPUS,
            ch_http_url="http://localhost:8123",
        )

    assert len(cases) == 1
    assert cases[0].gold_doc_id == _GOLD_DOC
    assert cases[0].example_id == "ex_001"


async def test_mine_from_clickhouse_no_failure_when_gold_retrieved() -> None:
    """If the gold doc is in the retrieved set, no FailureCase is emitted."""
    trace_id = "trace-ch-002"
    wf_rows = [{"trace_id": trace_id, "question": _QUESTION}]
    ret_rows = [
        {
            "trace_id": trace_id,
            "span_id": "sp-ret-2",
            "query": _QUESTION,
            "results": [
                {"passage_id": _WRONG_DOC, "score": 0.95, "rank": 1},
                {"passage_id": _GOLD_DOC, "score": 0.6, "rank": 2},
            ],
        }
    ]

    mock_client = _make_httpx_client(wf_rows, ret_rows)
    with patch("helix.rag.miner.miner.httpx.AsyncClient", return_value=mock_client):
        # No eval_results, as the finetune worker calls it: the gold-in-retrieved check decides.
        cases = await mine_from_clickhouse(
            [_EXAMPLE],
            None,
            _CORPUS,
            ch_http_url="http://localhost:8123",
        )

    assert cases == []


async def test_mine_from_clickhouse_parses_tuple_results() -> None:
    """Named Array(Tuple) results arrive as objects and are parsed to doc_id + score."""
    trace_id = "trace-ch-003"
    wf_rows = [{"trace_id": trace_id, "question": _QUESTION}]
    # ClickHouse >= 22.6 writes named tuples as JSON objects in JSONEachRow.
    ret_rows = [
        {
            "trace_id": trace_id,
            "span_id": "sp-ret-3",
            "query": _QUESTION,
            "results": [
                {"passage_id": _WRONG_DOC, "score": 0.77, "rank": 1},
                # ClickHouse writes a NaN score as null.
                {"passage_id": "wiki_nan", "score": None, "rank": 2},
            ],
        }
    ]

    mock_client = _make_httpx_client(wf_rows, ret_rows)
    with patch("helix.rag.miner.miner.httpx.AsyncClient", return_value=mock_client):
        cases = await mine_from_clickhouse(
            [_EXAMPLE],
            [_EVAL_FAIL],
            _CORPUS,
            ch_http_url="http://localhost:8123",
        )

    assert len(cases) == 1
    # retrieved_top_k is built from the rep_span results
    assert cases[0].hard_negatives == [_WRONG_DOC, "wiki_nan"]
