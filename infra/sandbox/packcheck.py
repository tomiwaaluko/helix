"""Daemon-free, dependency-free consistency checks of a rendered pack (stdlib only).

These re-derive facts from the pack's own bytes without the generator: the SQL is parsed back
and compared with `restore_expect.json`, cache keys are recomputed from the prompts, and the
authored/replayed bookkeeping is cross-checked. Run by `make sandbox-check` on the committed
pack, and by `packgen check` before the byte-for-byte regeneration.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import canonical
import packsql
import packtrust
from packsql import F32, Dec0, Json, Map, Ts

REPO = Path(__file__).resolve().parents[2]
PROMPTS = REPO / "worker" / "helix" / "workflows" / "prompts"


def _jsonl(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in data.decode("ascii").splitlines() if line]


def plain_row(columns: tuple[str, ...], values: list[Any]) -> dict[str, Any]:
    """A parsed row in the same plain form `restore_expect.json` uses."""
    out: dict[str, Any] = {}
    for col, v in zip(columns, values, strict=True):
        if isinstance(v, Ts):
            out[col] = {"offset_ms": v.offset_ms}
        elif isinstance(v, Json):
            out[col] = v.value
        elif isinstance(v, Map):
            out[col] = dict(v.items)
        elif isinstance(v, Dec0):
            out[col] = "0.000000"
        elif col == "results" and isinstance(v, list):
            out[col] = [{"passage_id": p, "score": packsql.f32(s), "rank": r} for p, s, r in v]
        elif col == "query_embedding" and isinstance(v, list):
            out[col] = [packsql.f32(x) for x in v]
        else:
            out[col] = v
    return out


def sql_rows(sql: str, dialect: packsql.Dialect) -> dict[str, list[dict[str, Any]]]:
    return {
        p.table: [plain_row(p.columns, r) for r in p.rows]
        for p in packsql.parse_inserts(sql, dialect)
    }


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return a == b or abs(a - b) <= abs(b) * 2**-23
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return bool(a == b) and isinstance(a, bool) == isinstance(b, bool)


def sql_matches_expect(files: Mapping[str, bytes]) -> list[str]:
    """The SQL and restore_expect.json, derived separately, must say the same thing."""
    errors: list[str] = []
    expect = json.loads(files["restore_expect.json"])
    for key, dialect, name in (("pg", "pg", "postgres.sql"), ("ch", "ch", "clickhouse.sql")):
        parsed = sql_rows(files[name].decode("ascii"), dialect)  # type: ignore[arg-type]
        want = expect[key]
        if set(parsed) != set(want):
            errors.append(
                f"{name}: tables {sorted(parsed)} differ from restore_expect {sorted(want)}"
            )
            continue
        for table, rows in parsed.items():
            if len(rows) != len(want[table]):
                errors.append(
                    f"{name}: {table} has {len(rows)} rows, restore_expect {len(want[table])}"
                )
                continue
            for i, (got, exp) in enumerate(zip(rows, want[table], strict=True)):
                if not _same(got, exp):
                    bad = sorted(k for k in exp if not _same(got.get(k), exp[k]))
                    errors.append(f"{name}: {table}[{i}] differs from restore_expect in {bad}")
                    break
    return errors


def _prompt(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


def cache_key(messages: list[dict[str, Any]]) -> str:
    """LLMCache.key for the pack's calls: temperature 0.0 and nothing else set."""
    payload = {"model": canonical.MODEL_NAME, "messages": messages, "temperature": 0.0}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def keys_recomputed(files: Mapping[str, bytes]) -> list[str]:
    """Recompute every cache key from the prompts, the corpus and the recorded evidence."""
    errors: list[str] = []
    docs = {r["id"]: r["text"] for r in _jsonl(files["corpus.jsonl"])}
    cache = {r["key"] for r in _jsonl(files["llm_cache.jsonl"])}
    used: set[str] = set()
    for ev in _jsonl(files["evidence.jsonl"]):
        decompose = cache_key(
            [
                {"role": "system", "content": _prompt("decompose.txt")},
                {"role": "user", "content": ev["question"]},
            ]
        )
        if decompose != ev["decompose_key"]:
            errors.append(f"{ev['question_id']}: decompose key does not match its prompt")
        used.add(ev["decompose_key"])
        if ev["kind"] != "offline-replay-evidence":
            continue
        flat = [d for per in ev["retrieved_doc_ids"] for d in per]
        evidence = "\n\n".join(f"[doc_id={d}] {docs[d]}" for d in flat)
        messages = [
            {"role": "system", "content": _prompt("synthesize.txt")},
            {"role": "user", "content": f"Question: {ev['question']}\n\nEvidence:\n{evidence}"},
        ]
        if cache_key(messages) != ev["synthesize_key"]:
            errors.append(f"{ev['question_id']}: synthesize key does not match its evidence")
        digest = hashlib.sha256(
            json.dumps(messages, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if digest != ev["synthesize_messages_sha256"]:
            errors.append(f"{ev['question_id']}: synthesize message hash does not match")
        used.add(ev["synthesize_key"])
    if used != cache:
        errors.append(f"cache holds {len(cache)} entries, evidence references {len(used)}")
    return errors


def world_checks(files: Mapping[str, bytes]) -> list[str]:
    errors: list[str] = []
    corpus = _jsonl(files["corpus.jsonl"])
    dataset = _jsonl(files["dataset.jsonl"])
    ids = [d["id"] for d in corpus]
    if len(corpus) != 420 or len(set(ids)) != 420:
        errors.append(f"corpus must hold 420 unique documents, has {len(corpus)}")
    for d in corpus:
        if not 60 <= len(d["text"].split()) <= 110 or d["source"] != "synthetic":
            errors.append(f"{d['id']}: length or source out of range")
            break
    if len(dataset) != 24:
        errors.append(f"dataset must hold 24 questions, has {len(dataset)}")
    for q in dataset:
        facts = q["expected_output"]["supporting_facts"]
        if len(facts) != 2 or any(f["doc_id"] not in set(ids) for f in facts):
            errors.append(f"{q['id']}: gold documents missing from the corpus")
    return errors


def telemetry_attempt_problems(
    pg: Mapping[str, list[dict[str, Any]]], ch: Mapping[str, list[dict[str, Any]]]
) -> list[str]:
    """No span, model call or retrieval may belong to a run whose root task is still `ready`:
    a task nobody has claimed has had no attempt, so it cannot have made one."""
    status = {t["run_id"]: t["status"] for t in pg["tasks"]}
    errors: list[str] = []
    for table in ("spans", "llm_calls", "retrievals"):
        stray = {r["run_id"] for r in ch[table] if status.get(r["run_id"]) == "ready"}
        errors += [
            f"{table}: run {rid[:8]} has telemetry but its root task was never claimed"
            for rid in sorted(stray)
        ]
    return errors


def bookkeeping(files: Mapping[str, bytes]) -> list[str]:
    """Replayed versus authored runs, one root task each, referential integrity, zero spend."""
    errors: list[str] = []
    m = json.loads(files["manifest.json"])
    pg, ch = (
        sql_rows(files["postgres.sql"].decode(), "pg"),
        sql_rows(files["clickhouse.sql"].decode(), "ch"),
    )
    runs = {r["id"]: r for r in pg["runs"]}
    tasks = pg["tasks"]
    if set(runs) != set(m["run_ids"]) or len(runs) != 24:
        errors.append("runs differ from the manifest or are not 24")
    if len(tasks) != len(runs) or {t["run_id"] for t in tasks} != set(runs):
        errors.append("every run must have exactly one root task")
    if any(t["node_id"] != "root" for t in tasks):
        errors.append("only root tasks exist in Postgres")
    for state, rid in m["runs_meta"]["authored"].items():
        meta = runs[rid]["metadata"]
        if (
            meta.get("provenance") != "authored-state"
            or runs[rid]["status"]
            != {
                "failed": "failed",
                "cancelled": "cancelled",
                "running": "running",
            }[state]
        ):
            errors.append(f"authored {state} run is not labelled and in its state")
    for rid in m["runs_meta"]["replayed"]:
        if (
            runs[rid]["metadata"].get("provenance") != "offline-replay"
            or runs[rid]["status"] != "succeeded"
        ):
            errors.append("a replayed run is not a labelled success")
    running_root = next(t for t in tasks if t["run_id"] == m["mutation_run_id"])
    if running_root["status"] != "ready" or running_root["attempts"] != 0:
        errors.append("the running run's root task must be ready with 0 attempts")
    failed = runs[m["runs_meta"]["authored"]["failed"]]
    if failed["output"] is not None or failed["error"] != {"message": "task failed"}:
        errors.append("a failed run keeps output NULL and error {message: task failed}")
    if "config" in pg["finetune_jobs"][0]:
        errors.append("finetune_jobs has no config column")
    task_ids = {t["id"] for t in tasks}
    if any(a["task_id"] not in task_ids for a in pg["task_attempts"]):
        errors.append("a task attempt points at a missing task")
    spans = ch["spans"]
    span_ids = {(s["trace_id"], s["span_id"]) for s in spans}
    if len(span_ids) != len(spans):
        errors.append("duplicate span ids")
    if any(
        s["parent_span_id"] and (s["trace_id"], s["parent_span_id"]) not in span_ids for s in spans
    ):
        errors.append("a span names a parent that does not exist")
    llm = ch["llm_calls"]
    llm_spans = {(s["trace_id"], s["span_id"]): s for s in spans if s["kind"] == "llm"}
    want_calls = 2 * len(m["runs_meta"]["replayed"]) + 2  # failed and cancelled made one each
    if len(llm) != want_calls or {(c["trace_id"], c["span_id"]) for c in llm} != set(llm_spans):
        errors.append(f"llm_calls must be {want_calls} rows joined one-to-one with the llm spans")
    errors += telemetry_attempt_problems(pg, ch)
    if any(c["cost_usd"] != "0.000000" for c in llm) or any(
        s["attributes"].get("cost_usd") != "0" or s["attributes"].get("cache_hit") != "false"
        for s in llm_spans.values()
    ):
        errors.append("every llm call and span must have zero cost and cache_hit=false")
    evals = ch["eval_events"]
    if len(evals) != 63 or len({e["example_id"] for e in evals}) != 21:
        errors.append("the baseline eval must hold 63 events over 21 examples")
    if any(e["run_id"] != "" or e["passed"] != (1 if e["score"] >= 1.0 else 0) for e in evals):
        errors.append("eval events must keep run_id '' and passed = score >= 1.0")
    return errors


def check_pack(pack: Path) -> list[str]:
    sizes, errors = packtrust.check_entries(pack)
    if errors:
        return errors
    files = {n: packtrust.read_nofollow(pack / n, s) for n, s in sizes.items()}
    errors = packtrust.validate_files(files)
    if errors:
        return errors
    for fn in (world_checks, sql_matches_expect, keys_recomputed, bookkeeping):
        errors += fn(files)
    return errors


__all__ = ["F32", "check_pack", "plain_row", "sql_rows"]
