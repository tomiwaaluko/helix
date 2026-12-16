"""Unit tests for mine_from_clickhouse — mocks httpx, no real ClickHouse needed."""

from __future__ import annotations

import base64
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from helix.eval.harness import Example
from helix.rag.miner.miner import mine_from_clickhouse
from helix.rag.trainer.triplets import build_triplets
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
        assert params == {
            "output_format_json_named_tuples_as_objects": "1",
            "max_execution_time": "60",
        }
        call_count += 1
        rows = ret_rows if content.startswith(b"SELECT trace_id, span_id") else wf_rows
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


async def test_mine_from_clickhouse_queries_are_bounded_and_auth_leaves_the_url() -> None:
    """Both queries carry the time window and a LIMIT; URL credentials become a header."""
    sqls: list[str] = []
    urls: list[httpx.URL] = []
    client = _make_httpx_client([{"trace_id": "t1", "question": _QUESTION}], [])
    post = client.post

    async def _record(url: httpx.URL, **kw: Any) -> MagicMock:
        urls.append(url)
        sqls.append(kw["content"].decode())
        return await post(url, **kw)

    client.post = _record
    with patch("helix.rag.miner.miner.httpx.AsyncClient", return_value=client) as ctor:
        await mine_from_clickhouse(
            [_EXAMPLE],
            None,
            _CORPUS,
            ch_http_url="http://helix:s3cret@localhost:8123",
            window_days=7,
            limit=50,
        )

    wf_sql, ret_sql = sqls
    # Per question, its newest non-failed run that has retrievals; the limit counts questions.
    assert "name = 'deep_research' AND status != 'error'" in wf_sql
    assert "trace_id IN (SELECT trace_id FROM retrievals WHERE" in wf_sql
    assert "ORDER BY start_time DESC LIMIT 1 BY question LIMIT 50" in wf_sql
    assert "FROM retrievals" in ret_sql and "LIMIT 64 BY trace_id" in ret_sql
    # The retrieval side reads exactly the runs the workflow query returned.
    assert "trace_id IN ('t1')" in ret_sql
    assert all("INTERVAL 7 DAY" in sql for sql in sqls)
    assert all(str(u) == "http://localhost:8123" for u in urls)
    auth = ctor.call_args.kwargs["auth"]
    header = next(auth.auth_flow(httpx.Request("POST", "http://x"))).headers["Authorization"]
    assert header == "Basic " + base64.b64encode(b"helix:s3cret").decode()


async def test_mine_from_clickhouse_logs_when_the_question_limit_is_hit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _make_httpx_client([{"trace_id": "t1", "question": _QUESTION}], [])
    with patch("helix.rag.miner.miner.httpx.AsyncClient", return_value=client):
        await mine_from_clickhouse(
            [_EXAMPLE], None, _CORPUS, ch_http_url="http://localhost:8123", limit=1
        )

    assert "hit limit=1 questions" in caplog.text


async def test_a_run_landing_between_the_two_queries_does_not_drop_the_chosen_run() -> None:
    """Retrievals are read for the traces the first query chose, not a fresh selection."""
    miss = [{"passage_id": _WRONG_DOC, "score": 0.8, "rank": 1}]
    hit = [{"passage_id": _GOLD_DOC, "score": 0.8, "rank": 1}]
    retrievals = {
        "t-old": {"trace_id": "t-old", "span_id": "s-old", "query": _QUESTION, "results": miss},
        "t-new": {"trace_id": "t-new", "span_id": "s-new", "query": _QUESTION, "results": hit},
    }

    async def _fake_ch(url: str, sql: str) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT trace_id, span_id"):
            return [{"trace_id": "t-old", "question": _QUESTION}]  # t-new lands right after
        if "FROM spans" in sql:  # a re-run selection now picks the newer run
            return [retrievals["t-new"]]
        return [r for t, r in retrievals.items() if f"'{t}'" in sql]

    with patch("helix.rag.miner.miner._ch_query", _fake_ch):
        cases = await mine_from_clickhouse(
            [_EXAMPLE], None, _CORPUS, ch_http_url="http://localhost:8123"
        )

    assert [c.span_id for c in cases] == ["s-old"]


async def test_retrieval_trace_ids_are_quoted_and_batched() -> None:
    sqls: list[str] = []
    examples = [
        Example(id=f"ex_{i}", input={"question": f"q{i}"}, expected_output={}, metadata={})
        for i in range(3)
    ]

    async def _fake_ch(url: str, sql: str) -> list[dict[str, Any]]:
        sqls.append(sql)
        if sql.startswith("SELECT trace_id, span_id"):
            return []
        return [{"trace_id": t, "question": f"q{i}"} for i, t in enumerate(["a", "b", "c'd"])]

    with (
        patch("helix.rag.miner.miner._ch_query", _fake_ch),
        patch("helix.rag.miner.miner._TRACE_IDS_PER_QUERY", 2),
    ):
        await mine_from_clickhouse(examples, None, _CORPUS, ch_http_url="http://localhost:8123")

    assert len(sqls) == 3  # one workflow query, then 2 + 1 trace ids
    assert "trace_id IN ('a', 'b')" in sqls[1]
    assert "trace_id IN ('c\\'d')" in sqls[2]


async def test_mined_cases_compose_into_triplets() -> None:
    """Un-mocked miner → triplets: only the ClickHouse query is faked.

    The finetune job's own canary retrievals (its trace, no deep_research span) are
    in the fake's retrieval rows too, and must not be mined.
    """
    canary_question = "Which passage is gold?"
    examples = [
        _EXAMPLE,
        Example(
            id="ex_002",
            input={"question": canary_question},
            expected_output={"supporting_facts": [{"doc_id": _GOLD_DOC, "sent": 0}]},
            metadata={},
        ),
    ]

    async def _fake_ch(url: str, sql: str) -> list[dict[str, Any]]:
        if not sql.startswith("SELECT trace_id, span_id"):
            return [{"trace_id": "t-prod", "question": _QUESTION}]
        miss = [{"passage_id": _WRONG_DOC, "score": 0.8, "rank": 1}]
        return [
            {"trace_id": "t-prod", "span_id": "s-prod", "query": _QUESTION, "results": miss},
            {
                "trace_id": "t-finetune",
                "span_id": "s-canary",
                "query": canary_question,
                "results": miss,
            },
        ]

    with patch("helix.rag.miner.miner._ch_query", _fake_ch):
        cases = await mine_from_clickhouse(
            examples, None, _CORPUS, ch_http_url="http://localhost:8123"
        )
    triplets = build_triplets(cases, _CORPUS)

    assert [c.span_id for c in cases] == ["s-prod"]
    assert len(triplets) > 0
