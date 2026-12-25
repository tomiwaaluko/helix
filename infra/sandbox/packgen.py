#!/usr/bin/env python3
"""Generate, check and replay the SBX-03 `demo-v1` pack, offline.

  generate --out DIR   run the real deep_research workflow over the fictional world with a
                       scripted model and write the pack (45 LLM calls, all cache misses)
  replay --pack DIR    restore the pack's cache into an empty directory and rerun every
                       question with both model functions refusing: every call must be a hit
  check --pack DIR     structural checks, then regenerate and compare byte for byte
  netcheck             prove from /proc and /sys that this process has no network

Needs the worker package (`helix`), `qdrant_client` and `rank_bm25` on the path, and must run
in a fresh network-denied process (`netless.sh`). There is no provider, key or network here.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.modules.setdefault("litellm", None)  # type: ignore[arg-type]  # a real model must be unimportable

import canonical  # noqa: E402
import packassets  # noqa: E402
import packllm  # noqa: E402
import packrender  # noqa: E402
from helix.eval.harness import Example, evaluate  # noqa: E402
from helix.eval.scorers import default_scorers  # noqa: E402
from helix.logging import SpanLogger, trace  # noqa: E402
from helix.rag.chunker import chunk_document  # noqa: E402
from helix.rag.indexer import index_corpus  # noqa: E402
from helix.rag.retriever import HybridRetriever  # noqa: E402
from helix.tools.bm25 import BM25Index  # noqa: E402
from helix.tools.embedder import DOCUMENT_PREFIX, QUERY_PREFIX, Embedder  # noqa: E402
from helix.tools.qdrant_adapter import QdrantAdapter  # noqa: E402
from helix.tools.reranker import Reranker  # noqa: E402
from helix.types import Answer  # noqa: E402
from helix.workflows import deep_research as dr  # noqa: E402
from packenv import env_problems, netless_problems  # noqa: E402
from packllm import CacheMiss, CountingCache, ScriptedModel  # noqa: E402
from packrender import EvalRec, LlmRec, RetrievalRec, RunRec  # noqa: E402
from packworld import Question, World, build_world  # noqa: E402
from qdrant_client import AsyncQdrantClient  # noqa: E402

REPLAYED = 21
AUTHORED = ("failed", "cancelled", "running")
COLLECTION = "sbx03-corpus"
DIMENSIONS = 16
_TOKEN = re.compile(r"\w+")


class PackGenError(RuntimeError):
    pass


# ── isolation ──


def ensure_netless() -> None:
    problems = netless_problems()
    if problems:
        raise PackGenError(
            "refusing to run: this process is not network-denied ("
            + "; ".join(problems[:3])
            + "). "
            "Run it through infra/sandbox/netless.sh; there is no fallback."
        )
    for module in ("litellm",):
        if sys.modules.get(module) is not None:
            raise PackGenError(f"{module} is importable; the model must be unreachable")


def install_audit_guard() -> None:
    """Secondary guard: any attempt to open a TCP/UDP endpoint or resolve a name raises."""

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
            raise PackGenError(f"network name lookup refused: {event}")
        if event in ("socket.connect", "socket.sendto", "socket.bind") and len(args) > 1:
            if isinstance(args[1], tuple):
                raise PackGenError(f"network endpoint refused: {event}")

    sys.addaudithook(hook)


# ── the offline retrieval stack ──


def words(text: str) -> int:
    return packllm.words(text)


def _strip(text: str) -> str:
    for prefix in (QUERY_PREFIX, DOCUMENT_PREFIX):
        if text.startswith(prefix):
            return text[len(prefix) :]
    return text


def hash_encode(texts: list[str], _batch: int) -> list[list[float]]:
    """16-dimensional hashed bag of words, L2-normalised, in pure Python."""
    out: list[list[float]] = []
    for text in texts:
        vec = [0.0] * DIMENSIONS
        for token in _TOKEN.findall(_strip(text).lower()):
            bucket = int.from_bytes(hashlib.sha256(token.encode()).digest()[:4], "big")
            vec[bucket % DIMENSIONS] += 1.0
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        out.append([x / norm for x in vec])
    return out


def overlap_predict(pairs: list[tuple[str, str]]) -> list[float]:
    """Reranker stand-in: the share of the query's distinct words found in the passage."""
    scores: list[float] = []
    for query, passage in pairs:
        q, p = set(_TOKEN.findall(query.lower())), set(_TOKEN.findall(passage.lower()))
        scores.append(len(q & p) / len(q) if q else 0.0)
    return scores


@dataclass
class Stack:
    retriever: HybridRetriever
    embedder: Embedder
    logger: SpanLogger
    spans_path: Path


async def build_stack(docs: Sequence[tuple[str, str]], work: Path) -> Stack:
    spans_path = work / "spans.jsonl"
    logger = SpanLogger(spans_path)
    corpus = work / "corpus.jsonl"
    corpus.write_text(
        "".join(json.dumps({"id": i, "text": t, "source": "synthetic"}) + "\n" for i, t in docs),
        encoding="utf-8",
    )
    adapter = QdrantAdapter(client=AsyncQdrantClient(location=":memory:"), span_logger=logger)
    embedder = Embedder(encode_fn=hash_encode, span_logger=logger)
    await index_corpus(
        corpus,
        COLLECTION,
        embedder=embedder,
        adapter=adapter,
        vector_size=DIMENSIONS,
        token_counter=words,
        span_logger=logger,
    )
    chunks = [
        c
        for doc_id, text in docs
        for c in chunk_document(
            doc_id, text, "synthetic", max_tokens=512, overlap_tokens=64, token_counter=words
        )
    ]
    reranker = Reranker(predict_fn=lambda pairs: overlap_predict(list(pairs)))
    retriever = HybridRetriever(
        embedder, adapter, BM25Index.build(chunks), reranker, span_logger=logger
    )
    return Stack(retriever, embedder, logger, spans_path)


# ── running questions ──


@dataclass
class Collected:
    index: int
    state: str
    question: Question
    run: RunRec
    answer: Answer | None
    evidence: dict[str, Any]


def _spans_of(path: Path, trace_id: str) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [r for r in rows if r["trace_id"] == trace_id]


def _llm_recs(spans: list[dict[str, Any]]) -> list[LlmRec]:
    kinds = iter(("decompose", "synthesize"))
    return [
        LlmRec(
            next(kinds),
            int(s["attributes"]["prompt_tokens"]),
            int(s["attributes"]["completion_tokens"]),
        )
        for s in spans
        if s["name"] == "llm_call"
    ]


def _retrieval_recs(
    stack: Stack, spans: list[dict[str, Any]], subqueries: list[str]
) -> list[RetrievalRec]:
    by_query = {s["attributes"]["query"]: s for s in spans if s["name"] == "retrieve"}
    out: list[RetrievalRec] = []
    for sq in subqueries:
        if sq not in by_query:
            continue
        hits = by_query[sq]["attributes"]["results"]
        results = tuple((h["doc_id"], float(h["score"])) for h in hits)
        embedding = tuple(stack.embedder.embed_queries([sq])[0])
        out.append(RetrievalRec(sq, embedding, results))
    return out


async def run_all(
    world: World,
    stack: Stack,
    cache: CountingCache,
    completion: Any,
    cost: Any,
    *,
    seed: int,
) -> list[Collected]:
    deps = dr.ResearchDeps(
        retriever=stack.retriever,
        top_k=packrender.TOP_K,
        model=canonical.MODEL_NAME,
        span_logger=stack.logger,
        cache=cache,
        completion_fn=completion,
        cost_fn=cost,
    )
    collected: list[Collected] = []
    for index, q in enumerate(world.questions):
        state = "replayed" if index < REPLAYED else AUTHORED[index - REPLAYED]
        tid = packrender.hexid(seed, "gen-trace", index, 32)
        before = len(cache.keylog)
        answer: Answer | None = None
        with trace(tid), dr.using_research_deps(deps):
            if state == "replayed":
                answer = await dr.deep_research.local(q.text)
            else:
                subs = await dr.decompose(q.text)
                if state == "failed":
                    await asyncio.gather(*(dr.retrieve(sq) for sq in subs))
                elif state == "cancelled":
                    await dr.retrieve(subs[0])
        spans = _spans_of(stack.spans_path, tid)
        keys = cache.keylog[before:]
        decomposed = json.loads(str(cache.peek(keys[0][0])["text"]))
        subqueries = [str(s) for s in decomposed]
        rec = RunRec(
            question_id=q.id,
            question=q.text,
            state=state,
            subqueries=subqueries,
            retrievals=_retrieval_recs(stack, spans, subqueries),
            llms=_llm_recs(spans),
            answer_repr=str(answer) if answer is not None else "",
        )
        evidence: dict[str, Any] = {
            "kind": "offline-replay-evidence" if state == "replayed" else "authored-state",
            "index": index,
            "run_id": packrender.uid(seed, "run", index),
            "question_id": q.id,
            "question": q.text,
            "state": state,
            "subqueries": subqueries,
            "retrieved_doc_ids": [[d for d, _ in r.results] for r in rec.retrievals],
            "node_ids": _node_ids(state, len(subqueries)),
            "decompose_key": keys[0][0],
        }
        if answer is not None:
            evidence.update(
                {
                    "synthesize_key": keys[1][0],
                    "synthesize_messages_sha256": keys[1][1],
                    "answer_text": answer.text,
                    "citations": [c.doc_id for c in answer.citations],
                    "retrieved_union": list(answer.metadata["retrieved_doc_ids"]),
                }
            )
        collected.append(Collected(index, state, q, rec, answer, evidence))
    return collected


def _node_ids(state: str, n_sub: int) -> list[str]:
    nodes = ["decompose#0", *(f"retrieve#{i + 1}" for i in range(n_sub))]
    if state in ("replayed", "failed"):
        nodes.append(f"synthesize#{n_sub + 1}")
    return nodes


class _Capture:
    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []

    async def record(self, _eval_id: str, events: list[dict[str, Any]]) -> None:
        self.batches.append(events)


async def run_eval(world: World, collected: list[Collected]) -> list[EvalRec]:
    """Score the replayed answers with the real harness and the three default scorers."""
    answers = {c.question.text: c.answer for c in collected if c.answer is not None}
    examples = [
        Example(
            id=c.question.id,
            input={"question": c.question.text},
            expected_output={
                "answer": c.question.answer,
                "supporting_facts": [{"doc_id": d} for d in c.question.gold_doc_ids],
            },
            metadata={"synthetic": True, "kind": c.question.kind},
        )
        for c in collected
        if c.answer is not None
    ]

    async def workflow_fn(inp: Mapping[str, Any]) -> Any:
        return answers[str(inp["question"])]

    capture = _Capture()
    report = await evaluate(
        workflow_fn,
        examples,
        default_scorers(),
        eval_id=canonical.EVAL_ID,
        concurrency=1,
        reporter=capture,
    )
    if report.examples_skipped:
        raise PackGenError("the harness skipped an example")
    out: dict[str, EvalRec] = {}
    for events in capture.batches:
        example_id = str(events[0]["example_id"])
        out[example_id] = EvalRec(
            example_id,
            {str(e["scorer"]): (float(e["score"]), e["details"] or None) for e in events},
        )
    return [out[ex.id] for ex in examples]


async def session(
    world: World, work: Path, cache: CountingCache, completion: Any, cost: Any, seed: int
) -> tuple[list[Collected], list[EvalRec]]:
    """Index, run every question and score them, all inside one event loop."""
    stack = await build_stack([(d.id, d.text) for d in world.docs], work)
    collected = await run_all(world, stack, cache, completion, cost, seed=seed)
    return collected, await run_eval(world, collected)


# ── generate ──


@dataclass
class PackResult:
    files: dict[str, bytes]
    summary: dict[str, Any] = field(default_factory=dict)


def _jsonl(rows: Sequence[Mapping[str, Any]]) -> bytes:
    text = "".join(
        json.dumps(r, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n" for r in rows
    )
    return text.encode("ascii")


def generate(seed: int = canonical.SEED_DEFAULT) -> PackResult:
    ensure_netless()
    bad = env_problems(os.environ)
    if bad:
        raise PackGenError("refusing to run: " + "; ".join(bad))
    world = build_world(seed)
    with tempfile.TemporaryDirectory(prefix="sbx03-gen-") as tmp:
        work = Path(tmp)
        model = ScriptedModel(world)
        cache = CountingCache(work / "data" / "llm_cache")
        collected, evals = asyncio.run(
            session(world, work, cache, model.completion, model.cost, seed)
        )
        entries = packassets.dump_cache(work / "data" / "llm_cache")
    if (
        cache.hits
        or len(cache.misses) != 45
        or model.completion_calls != 45
        or model.cost_calls != 45
    ):
        raise PackGenError(
            f"generation must be all misses: hits={len(cache.hits)} misses={len(cache.misses)} "
            f"completion_calls={model.completion_calls}"
        )
    rendered = packrender.render(seed, [c.run for c in collected], evals)
    files: dict[str, bytes] = {
        "corpus.jsonl": _jsonl(
            [{"id": d.id, "source": d.source, "text": d.text} for d in world.docs]
        ),
        "dataset.jsonl": _jsonl(
            [
                {
                    "id": q.id,
                    "input": {"question": q.text},
                    "expected_output": {
                        "answer": q.answer,
                        "supporting_facts": [{"doc_id": d} for d in q.gold_doc_ids],
                    },
                    "metadata": {"synthetic": True, "kind": q.kind},
                }
                for q in world.questions
            ]
        ),
        "llm_cache.jsonl": packassets.serialise(entries),
        "evidence.jsonl": _jsonl([c.evidence for c in collected]),
        "postgres.sql": rendered.postgres_sql.encode("ascii"),
        "clickhouse.sql": rendered.clickhouse_sql.encode("ascii"),
        "restore_expect.json": packrender.dumps(
            {
                "pack": "demo-v1",
                "pg": rendered.restore_expect["pg"],
                "ch": rendered.restore_expect["ch"],
            }
        ),
        "manifest.json": packrender.dumps(rendered.manifest),
    }
    files["digests.json"] = packrender.dumps(
        {n: {"bytes": len(b), "sha256": packrender.sha256(b)} for n, b in sorted(files.items())}
    )
    summary = {
        "files": len(files),
        "bytes": sum(len(b) for b in files.values()),
        "max_file": max(len(b) for b in files.values()),
        "hits": len(cache.hits),
        "misses": len(cache.misses),
        "completion_calls": model.completion_calls,
        "cost_calls": model.cost_calls,
    }
    return PackResult(dict(sorted(files.items())), summary)


def write_pack(result: PackResult, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for name, data in result.files.items():
        (out / name).write_bytes(data)


# ── replay ──


@dataclass
class ReplayReport:
    hits: int
    misses: int
    completion_calls: int
    cost_calls: int
    full: int
    authored: int
    profile: str
    errors: list[str]

    def line(self) -> str:
        return (
            f"REPLAY hits={self.hits} misses={self.misses} "
            f"completion_calls={self.completion_calls} "
            f"cost_calls={self.cost_calls} runs={self.full}+{self.authored} profile={self.profile}"
        )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _world_from_pack(pack: Path) -> World:
    from packworld import Doc

    docs = [Doc(r["id"], r["text"], r["source"]) for r in _read_jsonl(pack / "corpus.jsonl")]
    questions = []
    for r in _read_jsonl(pack / "dataset.jsonl"):
        gold = tuple(f["doc_id"] for f in r["expected_output"]["supporting_facts"])
        questions.append(
            Question(
                id=r["id"],
                kind=r["metadata"]["kind"],
                text=r["input"]["question"],
                answer=r["expected_output"]["answer"],
                gold_doc_ids=(gold[0], gold[1]),
                subqueries=(),
                bridge="",
                answer_sentence="",
                weak=False,
            )
        )
    return World(0, docs, questions)


def replay(pack: Path, *, verify_digests: bool = True) -> ReplayReport:
    ensure_netless()
    bad = env_problems(os.environ)
    if bad:
        raise PackGenError("refusing to run: " + "; ".join(bad))
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    if verify_digests:
        problems = digest_problems(pack)
        if problems:
            raise PackGenError("pack digests do not match: " + "; ".join(problems))
    world = _world_from_pack(pack)
    expect = json.loads((pack / "restore_expect.json").read_text(encoding="utf-8"))
    evidence = _read_jsonl(pack / "evidence.jsonl")
    calls = {"completion": 0, "cost": 0}

    async def completion(**kwargs: Any) -> Any:
        calls["completion"] += 1
        return await packllm.refuse_completion(**kwargs)

    def cost(raw: Any) -> float:
        calls["cost"] += 1
        return packllm.refuse_cost(raw)

    with tempfile.TemporaryDirectory(prefix="sbx03-replay-") as tmp:
        work = Path(tmp)
        packassets.restore(pack, work / "data")
        cache = CountingCache(work / "data" / "llm_cache")
        collected, evals = asyncio.run(
            session(world, work, cache, completion, cost, int(manifest["seed"]))
        )
    errors = compare_replay(collected, evals, evidence, expect, manifest)
    full = sum(1 for c in collected if c.state == "replayed")
    return ReplayReport(
        len(cache.hits),
        len(cache.misses),
        calls["completion"],
        calls["cost"],
        full,
        len(collected) - full,
        str(manifest.get("retrieval_profile", "")),
        errors,
    )


def compare_replay(
    collected: list[Collected],
    evals: list[EvalRec],
    evidence: list[dict[str, Any]],
    expect: Mapping[str, Any],
    manifest: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []
    if manifest.get("retrieval_profile") != canonical.RETRIEVAL_PROFILE:
        errors.append("retrieval profile differs from the generator's")
    if len(evidence) != len(collected):
        return errors + [f"evidence has {len(evidence)} runs, replay produced {len(collected)}"]
    outputs = {r["id"]: r["output"] for r in expect["pg"]["runs"]}
    for c, ev in zip(collected, evidence, strict=True):
        got = c.evidence
        for field_name in ev:
            if got.get(field_name) != ev[field_name]:
                errors.append(f"{c.question.id}: {field_name} differs from evidence.jsonl")
        if c.answer is not None:
            expected = outputs.get(got["run_id"])
            if expected != {"result": str(c.answer)}:
                errors.append(f"{c.question.id}: remote result envelope differs")
    rows = {(r["example_id"], r["scorer"]): r for r in expect["ch"]["eval_events"]}
    for e in evals:
        for scorer, (score, details) in e.scores.items():
            row = rows.get((e.example_id, scorer))
            if (
                row is None
                or row["score"] != score
                or row["details"] != packrender.details_text(details)
            ):
                errors.append(f"{e.example_id} {scorer}: score or details differ")
    if len(rows) != 3 * len(evals):
        errors.append(f"eval events: expected {3 * len(evals)}, found {len(rows)}")
    return errors


def digest_problems(pack: Path) -> list[str]:
    digests = json.loads((pack / "digests.json").read_text(encoding="utf-8"))
    problems: list[str] = []
    for name in canonical.PACK_FILES:
        if name == "digests.json":
            continue
        data = (pack / name).read_bytes()
        want = digests.get(name)
        if want is None or want["sha256"] != packrender.sha256(data) or want["bytes"] != len(data):
            problems.append(f"{name}: digest or size differs from digests.json")
    return problems


# ── check ──


def check(pack: Path) -> list[str]:
    """Structural checks of the committed pack, then byte-for-byte regeneration."""
    import packcheck

    errors = packcheck.check_pack(pack)
    if errors:
        return errors
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    fresh = generate(int(manifest["seed"]))
    for name, data in fresh.files.items():
        if (pack / name).read_bytes() != data:
            errors.append(f"{name}: differs from a fresh generation (not byte identical)")
    return errors


# ── CLI ──


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--seed", type=int, default=canonical.SEED_DEFAULT)
    g.add_argument("--out", required=True)
    r = sub.add_parser("replay")
    r.add_argument("--pack", required=True)
    c = sub.add_parser("check")
    c.add_argument("--pack", required=True)
    sub.add_parser("netcheck")
    ns = ap.parse_args(argv)
    install_audit_guard()
    try:
        if ns.cmd == "netcheck":
            problems = netless_problems()
            print("NETLESS ok" if not problems else "NOT NETLESS " + "; ".join(problems))
            return 1 if problems else 0
        if ns.cmd == "generate":
            result = generate(ns.seed)
            write_pack(result, Path(ns.out))
            print(f"GENERATED {result.summary}")
            return 0
        if ns.cmd == "replay":
            report = replay(Path(ns.pack))
            for e in report.errors:
                print(f"REPLAY MISMATCH {e}", file=sys.stderr)
            print(report.line())
            ok = (
                not report.errors
                and report.misses == 0
                and report.completion_calls == 0
                and report.cost_calls == 0
                and report.hits == 2 * report.full + report.authored
            )
            return 0 if ok else 1
        errors = check(Path(ns.pack))
        for e in errors:
            print(f"PACK FAIL {e}", file=sys.stderr)
        if errors:
            return 1
        pack = Path(ns.pack)
        sizes = [(pack / n).stat().st_size for n in canonical.PACK_FILES]
        print(
            f"PACK files={len(sizes)} total_bytes={sum(sizes)} max_file={max(sizes)} "
            "byte_identical=true"
        )
        return 0
    except (PackGenError, CacheMiss, FileExistsError, ValueError) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
