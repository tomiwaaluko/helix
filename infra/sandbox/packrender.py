"""Turn replayed run records into the pack's SQL, expectations and manifest (stdlib only).

Nothing here touches a clock or a random source. Inputs are plain records measured by
`packgen` (answers, retrievals, scores); outputs are bytes. Every instant is an offset in
milliseconds before the restore anchor, so the same records always render the same bytes.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import uuid
from dataclasses import dataclass, field
from typing import Any

import canonical
import packsql
from packsql import F32, Dec0, Json, Map, Ts

_NS = uuid.UUID("6f1c2b0e-3a41-4d5e-9b7a-5d3c1e8f2a10")
SCORERS = ("answer_f1", "citation_precision", "retrieval_recall@10")
TOP_K = 5
RETRIEVER = "hybrid+reranked"
PROVIDER = "synthetic"
WORKER_NAME = "worker-sbx03"
FAIL_MESSAGE = "synthesize failed: synthetic model backend unavailable"
MIN = 60_000


@dataclass(frozen=True)
class RetrievalRec:
    query: str
    embedding: tuple[float, ...]
    results: tuple[tuple[str, float], ...]  # (doc_id, reranker score), best first


@dataclass(frozen=True)
class LlmRec:
    kind: str  # decompose | synthesize
    prompt_tokens: int
    completion_tokens: int


@dataclass
class RunRec:
    question_id: str
    question: str
    state: str  # replayed | failed | cancelled | running
    subqueries: list[str]
    retrievals: list[RetrievalRec]
    llms: list[LlmRec]
    answer_repr: str = ""


@dataclass(frozen=True)
class EvalRec:
    example_id: str
    scores: dict[str, tuple[float, dict[str, Any] | None]]


@dataclass
class Rendered:
    postgres_sql: str
    clickhouse_sql: str
    restore_expect: dict[str, Any]
    manifest: dict[str, Any]
    pg_rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    ch_rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def uid(seed: int, kind: str, n: int = 0) -> str:
    return str(uuid.uuid5(_NS, f"helix-sbx03/{seed}/{kind}/{n}"))


def hexid(seed: int, kind: str, n: int, width: int) -> str:
    return hashlib.sha256(f"helix-sbx03/{seed}/{kind}/{n}".encode()).hexdigest()[:width]


def jitter(seed: int, label: str, lo: int, hi: int) -> int:
    digest = hashlib.sha256(f"helix-sbx03/{seed}/jitter/{label}".encode()).digest()
    return lo + int.from_bytes(digest[:4], "big") % (hi - lo)


# ── spans ──


@dataclass
class Span:
    key: str
    name: str
    kind: str
    parent: str | None
    start: int  # ms after the run began
    end: int
    status: str = "ok"
    message: str = ""
    attrs: dict[str, str] = field(default_factory=dict)


def _node(name: str, index: int) -> str:
    return f"{name}#{index}"


def build_spans(rec: RunRec, seed: int, n: int) -> list[Span]:
    """The workflow, task, llm and retrieval spans of one run, with deterministic timing."""
    q = rec.question
    spans: list[Span] = []
    if rec.state == "running":
        # A freshly dispatched run: its root task is `ready` with 0 attempts, nobody has claimed
        # it, so it has no spans, model calls or retrievals. The decompose call stays in the
        # offline evidence and the cache only.
        return spans
    root = "workflow" if rec.state in ("replayed", "failed") else None
    d1 = jitter(seed, f"{n}/llm1", 900, 1900)
    dec = Span("decompose", _node("decompose", 0), "task", root, 8, 12 + d1 + 6)
    spans.append(dec)
    spans.append(
        Span("llm1", "llm_call", "llm", "decompose", 12, 12 + d1, attrs=_llm_attrs(rec.llms[0]))
    )
    cursor = dec.end + 4
    retrievals = rec.retrievals
    ends = []
    for i, r in enumerate(retrievals):
        dur = jitter(seed, f"{n}/ret{i}", 120, 420)
        start = cursor + 10 * i
        task = Span(f"rtask{i}", _node("retrieve", i + 1), "task", root, start, start + dur + 9)
        spans.append(task)
        spans.append(
            Span(
                f"ret{i}",
                "retrieve",
                "retrieval",
                f"rtask{i}",
                start + 5,
                start + 5 + dur,
                attrs=_retrieval_attrs(r),
            )
        )
        ends.append(task.end)
    if rec.state in ("replayed", "failed"):
        s_start = (max(ends) if ends else cursor) + 3
        s_node = _node("synthesize", len(rec.subqueries) + 1)
        if rec.state == "replayed":
            d2 = jitter(seed, f"{n}/llm2", 1400, 2600)
            spans.append(Span("synth", s_node, "task", "workflow", s_start, s_start + 6 + d2 + 6))
            spans.append(
                Span(
                    "llm2",
                    "llm_call",
                    "llm",
                    "synth",
                    s_start + 6,
                    s_start + 6 + d2,
                    attrs=_llm_attrs(rec.llms[1]),
                )
            )
            wf_end = s_start + 6 + d2 + 6 + 5
            spans.insert(0, Span("workflow", "deep_research", "workflow", None, 0, wf_end))
        else:
            spans.append(
                Span(
                    "synth",
                    s_node,
                    "task",
                    "workflow",
                    s_start,
                    s_start + 30,
                    status="error",
                    message=FAIL_MESSAGE,
                )
            )
            spans.insert(
                0,
                Span(
                    "workflow",
                    "deep_research",
                    "workflow",
                    None,
                    0,
                    s_start + 30 + 5,
                    status="error",
                    message=FAIL_MESSAGE,
                ),
            )
    for s in spans:
        s.attrs.update({"synthetic": "true", "evidence": "offline-local"})
        if s.key == "workflow":
            s.attrs["question"] = q
        if s.kind == "task":
            s.attrs["node_id"] = s.name
    return spans


def _llm_attrs(llm: LlmRec) -> dict[str, str]:
    return {
        "kind": "llm",
        "model": canonical.MODEL_NAME,
        "provider": PROVIDER,
        "prompt_tokens": str(llm.prompt_tokens),
        "completion_tokens": str(llm.completion_tokens),
        "cost_usd": "0",
        "cache_hit": "false",
        "replayed": "false",
    }


def _retrieval_attrs(r: RetrievalRec) -> dict[str, str]:
    results = [
        {"chunk_id": f"{doc}#chunk0", "doc_id": doc, "score": score} for doc, score in r.results
    ]
    return {
        "kind": "retrieval",
        "query": r.query,
        "retriever": RETRIEVER,
        "top_k": str(TOP_K),
        "results": json.dumps(results, separators=(",", ":")),
    }


# ── the world of rows ──


@dataclass
class _Ids:
    seed: int

    def run(self, n: int) -> str:
        return uid(self.seed, "run", n)

    def root(self, n: int) -> str:
        return uid(self.seed, "task-root", n)

    def attempt(self, n: int) -> str:
        return uid(self.seed, "attempt", n)

    def trace(self, n: int) -> str:
        return hexid(self.seed, "trace", n, 32)

    def span(self, n: int, key: str) -> str:
        return hexid(self.seed, f"span/{key}", n, 16)

    @property
    def workflow(self) -> str:
        return uid(self.seed, "workflow", 0)

    @property
    def worker(self) -> str:
        return uid(self.seed, "worker", 0)

    @property
    def finetune(self) -> str:
        return uid(self.seed, "finetune-job", 0)

    @property
    def embedding(self) -> str:
        return uid(self.seed, "embedding-job", 0)


def run_offsets(seed: int, runs: list[RunRec]) -> list[int]:
    """Start offset (ms before the anchor) of every run: newest replayed run 3 minutes old,
    the rest spread over the last ~60 hours, authored states closer to now."""
    replayed = [i for i, r in enumerate(runs) if r.state == "replayed"]
    out = [0] * len(runs)
    cursor = 3 * MIN
    for i in reversed(replayed):
        out[i] = cursor
        cursor += 150 * MIN + jitter(seed, f"gap/{i}", 0, 20 * MIN)
    fixed = {"failed": 95 * MIN, "cancelled": 26 * MIN, "running": 9 * MIN}
    for i, r in enumerate(runs):
        if r.state != "replayed":
            out[i] = fixed[r.state] + jitter(seed, f"auth/{i}", 0, 2 * MIN)
    return out


def _times(base: int, e: int) -> Ts:
    return Ts(base - e)


def render(
    seed: int,
    runs: list[RunRec],
    evals: list[EvalRec],
) -> Rendered:
    ids = _Ids(seed)
    offsets = run_offsets(seed, runs)
    pg: dict[str, list[dict[str, Any]]] = {t: [] for t in canonical.PG_PACK_TABLES}
    ch: dict[str, list[dict[str, Any]]] = {t: [] for t in canonical.CH_PACK_TABLES}
    pg["workflows"].append(
        {
            "id": ids.workflow,
            "name": canonical.WORKFLOW_NAME,
            "version": 1,
            "spec": Json({"nodes": []}),
            "registered_at": Ts(70 * 60 * MIN),
            "registered_by": canonical.SUBMITTED_BY,
        }
    )
    api: dict[str, Any] = {"spans": {}, "runs": {}}
    for n, rec in enumerate(runs):
        base = offsets[n]
        spans = build_spans(rec, seed, n)
        _run_rows(seed, ids, n, rec, base, spans, pg, ch)
        api["spans"][ids.run(n)] = (base, spans)
    _eval_rows(evals, ch)
    fine = _jobs(ids, runs, evals, pg)
    expect_rows = {
        "pg": {t: [_plain(r) for r in rows] for t, rows in pg.items()},
        "ch": {t: [_plain(r) for r in rows] for t, rows in ch.items()},
    }
    pg_sql = _header("Postgres") + "".join(
        packsql.insert_statement(
            t,
            canonical.PG_INSERT_COLUMNS[t],
            [[r[c] for c in canonical.PG_INSERT_COLUMNS[t]] for r in pg[t]],
            "pg",
        )
        for t in canonical.PG_PACK_TABLES
    )
    ch_sql = _header("ClickHouse") + "".join(
        packsql.insert_statement(
            t,
            canonical.CH_INSERT_COLUMNS[t],
            [[r[c] for c in canonical.CH_INSERT_COLUMNS[t]] for r in ch[t]],
            "ch",
        )
        for t in canonical.CH_PACK_TABLES
    )
    manifest = _manifest(seed, ids, runs, pg, ch, evals, api, fine)
    return Rendered(pg_sql, ch_sql, expect_rows, manifest, pg, ch)


def _header(dialect: str) -> str:
    return (
        f"-- SBX-03 demo-v1 pack, {dialect} rows. Synthetic only; INSERT statements only.\n"
        f"-- Every instant is {canonical.ANCHOR_TOKEN} minus an offset; `verify.py seed` replaces\n"
        "-- the token with one restore-time anchor shared by both stores.\n"
    )


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, Ts):
            out[k] = {"offset_ms": v.offset_ms}
        elif isinstance(v, Json):
            out[k] = v.value
        elif isinstance(v, Map):
            out[k] = dict(v.items)
        elif isinstance(v, Dec0):
            out[k] = "0.000000"
        elif isinstance(v, F32):
            out[k] = packsql.f32(v.value)
        elif isinstance(v, list):
            out[k] = [packsql.f32(x.value) if isinstance(x, F32) else x for x in v]
        else:
            out[k] = v
    if "results" in out and isinstance(row.get("results"), list):
        out["results"] = [
            {"passage_id": p, "score": packsql.f32(s.value), "rank": r}
            for p, s, r in row["results"]
        ]
    return out


def _run_rows(
    seed: int,
    ids: _Ids,
    n: int,
    rec: RunRec,
    base: int,
    spans: list[Span],
    pg: dict[str, list[dict[str, Any]]],
    ch: dict[str, list[dict[str, Any]]],
) -> None:
    run_id, root, trace = ids.run(n), ids.root(n), ids.trace(n)
    meta = {
        "synthetic": True,
        "provenance": "offline-replay" if rec.state == "replayed" else "authored-state",
    }
    question = {"question": rec.question}
    wf = next((s for s in spans if s.key == "workflow"), None)
    started = Ts(base - 30)
    status = {"replayed": "succeeded", "failed": "failed"}.get(rec.state, rec.state)
    output: Any = None
    error: Any = None
    finished: Ts | None = None
    root_status, root_out, attempts = "ready", None, 0
    if rec.state == "replayed":
        output = Json({"result": rec.answer_repr})
        root_status, root_out, attempts = "succeeded", Json({"result": rec.answer_repr}), 1
        assert wf is not None
        finished = _times(base, wf.end + 12)
    elif rec.state == "failed":
        error = Json({"message": "task failed"})
        root_status, root_out, attempts = "failed", Json({}), 1
        assert wf is not None
        finished = _times(base, wf.end + 12)
    elif rec.state == "cancelled":
        root_status = "cancelled"
    pg["runs"].append(
        {
            "id": run_id,
            "workflow_id": ids.workflow,
            "status": status,
            "input": Json(question),
            "output": output,
            "error": error,
            "submitted_at": Ts(base),
            "started_at": started,
            "finished_at": finished,
            "submitted_by": canonical.SUBMITTED_BY,
            "metadata": Json(meta),
            "trace_id": trace,
        }
    )
    pg["tasks"].append(
        {
            "id": root,
            "run_id": run_id,
            "node_id": "root",
            "status": root_status,
            "input": Json(question),
            "output": root_out,
            "attempts": attempts,
        }
    )
    if rec.state in ("replayed", "failed"):
        assert wf is not None
        pg["task_attempts"].append(
            {
                "id": ids.attempt(n),
                "task_id": root,
                "attempt_number": 1,
                "worker_id": ids.worker,
                "status": root_status,
                "started_at": Ts(base - 40),
                "finished_at": _times(base, wf.end + 10),
                "error": Json({"message": FAIL_MESSAGE}) if rec.state == "failed" else None,
                "span_id": ids.span(n, "workflow"),
            }
        )
    for s in spans:
        attrs = dict(s.attrs)
        attrs.update(
            {"run_id": run_id, "task_id": root, "worker_id": ids.worker, "attempt_number": "1"}
        )
        ch["spans"].append(
            {
                "trace_id": trace,
                "span_id": ids.span(n, s.key),
                "parent_span_id": "" if s.parent is None else ids.span(n, s.parent),
                "run_id": run_id,
                "task_id": root,
                "attempt_number": 1,
                "name": s.name,
                "kind": s.kind,
                "start_time": _times(base, s.start),
                "end_time": _times(base, s.end),
                "status": s.status,
                "status_message": s.message,
                "service_name": canonical.SERVICE_NAME,
                "worker_id": ids.worker,
                "attributes": Map(tuple(sorted(attrs.items()))),
            }
        )
    llm_spans = [s for s in spans if s.kind == "llm"]
    for s, llm in zip(llm_spans, rec.llms[: len(llm_spans)], strict=True):
        ch["llm_calls"].append(
            {
                "trace_id": trace,
                "span_id": ids.span(n, s.key),
                "run_id": run_id,
                "provider": PROVIDER,
                "model": canonical.MODEL_NAME,
                "prompt_tokens": llm.prompt_tokens,
                "completion_tokens": llm.completion_tokens,
                "total_tokens": llm.prompt_tokens + llm.completion_tokens,
                "cost_usd": Dec0(),
                "start_time": _times(base, s.start),
                "duration_ms": s.end - s.start,
                "status": "ok",
                "prompt_uri": "",
                "completion_uri": "",
            }
        )
    ret_spans = [s for s in spans if s.kind == "retrieval"]
    for s, r in zip(ret_spans, rec.retrievals, strict=True):
        ch["retrievals"].append(
            {
                "trace_id": trace,
                "span_id": ids.span(n, s.key),
                "run_id": run_id,
                "query": r.query,
                "query_embedding": [F32(x) for x in r.embedding],
                "retriever": RETRIEVER,
                "top_k": TOP_K,
                "results": [
                    (doc, F32(score), rank) for rank, (doc, score) in enumerate(r.results, 1)
                ],
                "gold_passage_id": "",
                "recall_at_k": 0,
                "start_time": _times(base, s.start),
                "duration_ms": s.end - s.start,
            }
        )


def details_text(details: dict[str, Any] | None) -> str:
    """What the orchestrator stores in eval_events.details: Go's compact, key-sorted JSON,
    and an empty string when the scorer gave no details."""
    if not details:
        return ""
    return json.dumps(details, sort_keys=True, separators=(",", ":"))


def _eval_rows(evals: list[EvalRec], ch: dict[str, list[dict[str, Any]]]) -> None:
    for k, ev in enumerate(evals):
        stamp = Ts(30 * MIN - 7_000 * k)  # one POST per example: one shared timestamp
        for scorer in SCORERS:
            score, details = ev.scores[scorer]
            ch["eval_events"].append(
                {
                    "eval_id": canonical.EVAL_ID,
                    "example_id": ev.example_id,
                    "run_id": "",
                    "scorer": scorer,
                    "score": float(score),
                    "passed": 1 if score >= 1.0 else 0,
                    "details": details_text(details),
                    "timestamp": stamp,
                }
            )


@dataclass
class _Jobs:
    failures: int
    triplets: int
    before: float
    after: float
    outcome: str


def _jobs(
    ids: _Ids, runs: list[RunRec], evals: list[EvalRec], pg: dict[str, list[dict[str, Any]]]
) -> _Jobs:
    recalls = [e.scores["retrieval_recall@10"][0] for e in evals]
    before = statistics.fmean(recalls)
    failures = sum(1 for r in recalls if r < 1.0)
    if failures:
        after, triplets, outcome = min(1.0, round(before + 0.0625, 4)), 3 * failures, "promoted"
    else:
        after, triplets, outcome = before, 0, "no_failures"
    newest = max((i for i, r in enumerate(runs) if r.state == "replayed"))
    pg["finetune_jobs"].append(
        {
            "id": ids.finetune,
            "run_id": ids.run(newest),
            "status": "done",
            "train_split": "sbx03_train",
            "eval_split": "sbx03_eval",
            "corpus_alias": "corpus.active",
            "failures": failures,
            "triplets": triplets,
            "before_recall": before,
            "after_recall": after,
            "outcome": outcome,
            "error": None,
            "created_at": Ts(20 * MIN),
            "updated_at": Ts(12 * MIN),
        }
    )
    pg["embedding_jobs"].append(
        {
            "id": ids.embedding,
            "finetune_job_id": ids.finetune,
            "base_model": "synthetic-hash16",
            "status": "promoted" if outcome == "promoted" else outcome,
            "config": Json({"synthetic": True, "provenance": "authored", "epochs": 1}),
            "triplets_count": triplets,
            "metrics": Json({"recall_at_10": after, "recall_before": before}),
            "artifact_uri": None,
            "created_at": Ts(18 * MIN),
            "promoted_at": Ts(12 * MIN) if outcome == "promoted" else None,
        }
    )
    return _Jobs(failures, triplets, before, after, outcome)


# ── manifest and its expectations ──


def _manifest(
    seed: int,
    ids: _Ids,
    runs: list[RunRec],
    pg: dict[str, list[dict[str, Any]]],
    ch: dict[str, list[dict[str, Any]]],
    evals: list[EvalRec],
    api: dict[str, Any],
    jobs: _Jobs,
) -> dict[str, Any]:
    replayed = [i for i, r in enumerate(runs) if r.state == "replayed"]
    by_state = {r.state: i for i, r in enumerate(runs) if r.state != "replayed"}
    trace_n = max(replayed)
    mut_n = by_state["running"]
    trace_run, mut_run = ids.run(trace_n), ids.run(mut_n)
    root = ids.root

    def run_view(n: int) -> dict[str, Any]:
        row = pg["runs"][n]
        return {
            "id": row["id"],
            "workflow_id": ids.workflow,
            "status": row["status"],
            "submitted_by": canonical.SUBMITTED_BY,
            "trace_id": row["trace_id"],
        }

    def run_detail(n: int) -> dict[str, Any]:
        task = pg["tasks"][n]
        return {
            "id": ids.run(n),
            "workflow_id": ids.workflow,
            "status": pg["runs"][n]["status"],
            "trace_id": ids.trace(n),
            "task_ids": [root(n)],
            "tasks": [
                {
                    "id": root(n),
                    "run_id": ids.run(n),
                    "node_id": "root",
                    "status": task["status"],
                    "attempts": task["attempts"],
                }
            ],
        }

    base_t, spans_t = api["spans"][trace_run]
    trace_spans = [
        {
            k: v
            for k, v in {
                "span_id": ids.span(trace_n, s.key),
                "parent_span_id": "" if s.parent is None else ids.span(trace_n, s.parent),
                "run_id": trace_run,
                "task_id": root(trace_n),
                "attempt_number": 1,
                "name": s.name,
                "kind": s.kind,
                "duration_ms": s.end - s.start,
                "status": s.status,
                "service_name": canonical.SERVICE_NAME,
            }.items()
            if not (k == "parent_span_id" and v == "")
        }
        for s in sorted(spans_t, key=lambda s: s.start)
    ]
    sc_rows: dict[str, list[float]] = {name: [] for name in SCORERS}
    for e in evals:
        for name in SCORERS:
            sc_rows[name].append(e.scores[name][0])
    events = sorted(ch["eval_events"], key=lambda r: (r["example_id"], r["scorer"]))
    eval_events = []
    for r in events:
        item: dict[str, Any] = {
            "eval_id": r["eval_id"],
            "example_id": r["example_id"],
            "scorer": r["scorer"],
            "score": r["score"],
            "passed": bool(r["passed"]),
        }
        if r["details"]:
            item["details"] = r["details"]
        eval_events.append(item)
    trace_ret = sorted(
        (r for r in ch["retrievals"] if r["run_id"] == trace_run),
        key=lambda r: _off(r["start_time"]),
    )
    trace_llm = sorted(
        (r for r in ch["llm_calls"] if r["run_id"] == trace_run),
        key=lambda r: _off(r["start_time"]),
    )
    newest_llm = trace_llm[0]
    answer = pg["runs"][trace_n]["output"].value
    fj, ej = pg["finetune_jobs"][0], pg["embedding_jobs"][0]
    expect: dict[str, Any] = {
        "postgres_counts": {t: len(pg[t]) for t in canonical.PG_PACK_TABLES},
        "clickhouse_counts": {t: len(ch[t]) for t in canonical.CH_PACK_TABLES},
        "runs": {
            ids.run(n): run_view(n)
            for n in (trace_n, mut_n, by_state["failed"], by_state["cancelled"])
        },
        "run_detail": run_detail(trace_n),
        "run_output": answer,
        "mutation_run_detail": run_detail(mut_n),
        "trace": {"trace_id": ids.trace(trace_n), "spans": trace_spans},
        "eval_summary": {
            "eval_id": canonical.EVAL_ID,
            "examples": len(events),
            "scorers": [
                {"scorer": s, "mean": statistics.fmean(sc_rows[s]), "n": len(sc_rows[s])}
                for s in sorted(SCORERS)
            ],
        },
        "eval_events": eval_events,
        "retrievals": [
            {
                "trace_id": r["trace_id"],
                "span_id": r["span_id"],
                "run_id": r["run_id"],
                "query": r["query"],
                "retriever": RETRIEVER,
                "top_k": TOP_K,
                "recall_at_k": 0,
                "duration_ms": r["duration_ms"],
            }
            for r in trace_ret
        ],
        "llm_calls": [
            {
                "trace_id": r["trace_id"],
                "span_id": r["span_id"],
                "run_id": r["run_id"],
                "provider": PROVIDER,
                "model": canonical.MODEL_NAME,
                "prompt_tokens": r["prompt_tokens"],
                "completion_tokens": r["completion_tokens"],
                "total_tokens": r["total_tokens"],
                "cost_usd": 0,
                "duration_ms": r["duration_ms"],
                "status": "ok",
            }
            for r in trace_llm
        ],
        "finetune_job": {
            "id": fj["id"],
            "run_id": fj["run_id"],
            "status": fj["status"],
            "train_split": fj["train_split"],
            "eval_split": fj["eval_split"],
            "corpus_alias": fj["corpus_alias"],
            "failures": fj["failures"],
            "triplets": fj["triplets"],
            "before_recall": fj["before_recall"],
            "after_recall": fj["after_recall"],
            "outcome": fj["outcome"],
        },
        "embedding_job": {
            "id": ej["id"],
            "finetune_job_id": ej["finetune_job_id"],
            "base_model": ej["base_model"],
            "status": ej["status"],
            "triplets_count": ej["triplets_count"],
            "config": ej["config"].value,
            "metrics": ej["metrics"].value,
        },
        "clickhouse_llm_call_types": {
            "prompt_tokens": "UInt32",
            "completion_tokens": "UInt32",
            "total_tokens": "UInt32",
            "cost_usd": "Decimal(10, 6)",
            "start_time": "DateTime64(9, 'UTC')",
            "duration_ms": "UInt32",
            "status": "LowCardinality(String)",
        },
        "clickhouse_llm_call_row": {
            "prompt_tokens": newest_llm["prompt_tokens"],
            "completion_tokens": newest_llm["completion_tokens"],
            "total_tokens": newest_llm["total_tokens"],
            "cost_usd": 0,
            "duration_ms": newest_llm["duration_ms"],
            "status": "ok",
        },
    }
    return {
        "pack": "demo-v1",
        "pack_format": canonical.PACK_FORMAT,
        "synthetic": True,
        "seed": seed,
        "model": canonical.MODEL_NAME,
        "schema": {"pg_version": canonical.PG_VERSION, "ch_tables": list(canonical.CH_PACK_TABLES)},
        "retrieval_profile": canonical.RETRIEVAL_PROFILE,
        "run_ids": [ids.run(n) for n in range(len(runs))],
        "trace_run_id": trace_run,
        "mutation_run_id": mut_run,
        "eval_ids": [canonical.EVAL_ID],
        "finetune_job_ids": [ids.finetune],
        "embedding_job_ids": [ids.embedding],
        "runs_meta": {
            "replayed": [ids.run(n) for n in replayed],
            "authored": {state: ids.run(n) for state, n in sorted(by_state.items())},
        },
        "authored_jobs": [ids.finetune, ids.embedding],
        "expect": expect,
    }


def _off(value: Any) -> int:
    return int(value.offset_ms)


def dumps(obj: Any) -> bytes:
    """Canonical JSON bytes: sorted keys, two-space indent, LF, ASCII only, final newline."""
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
