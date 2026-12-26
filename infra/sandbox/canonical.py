"""Canonical schema facts for the SBX-03 pack (stdlib only, shared by host and verifier).

Everything here is a constant in code on purpose: the verifier never takes a table, column
list or expected schema from the pack it is verifying. Unit tests pin these constants to
`migrations/` so a schema drift fails the daemon-free check instead of a live restore.
"""

from __future__ import annotations

import re

PACK_FORMAT = 2
RETRIEVAL_PROFILE = "sbx03-hash16-bm25-overlap-v1"
ANCHOR_TOKEN = "__SBX_RESTORE_ANCHOR__"
ANCHOR_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$")
# The pinned pack describes its original insert schema. The reviewed outbox, lease, and
# retention-index migrations leave those inserts valid and add no rows of their own.
PG_VERSION = 202612150001
PG_RESTORE_VERSION = 202612260001
PG_RESTORE_DEFAULTS: dict[str, dict[str, int | None]] = {
    "runs": {"idempotency_key": None},
    "tasks": {"attempt": 1, "claimed_by": None, "lease_expires_at": None},
}
EVAL_ID = "sbx03-baseline-v1"
MODEL_NAME = "helix-sandbox/synthetic-v1"
WORKFLOW_NAME = "deep_research"
SUBMITTED_BY = "sbx03-seed"
SERVICE_NAME = "sbx03-seed"
SEED_DEFAULT = 3

PACK_FILES = (
    "manifest.json",
    "corpus.jsonl",
    "dataset.jsonl",
    "llm_cache.jsonl",
    "evidence.jsonl",
    "postgres.sql",
    "clickhouse.sql",
    "restore_expect.json",
    "digests.json",
)
MAX_FILE_BYTES = 900_000
MAX_PACK_BYTES = 3_000_000
PACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")

# The application tables on the restore target (excluding schema_migrations).
PG_APP_TABLES = (
    "workflows",
    "runs",
    "tasks",
    "task_attempts",
    "checkpoints",
    "dead_letter_queue",
    "workers",
    "datasets",
    "evals",
    "embedding_jobs",
    "failure_cases",
    "finetune_jobs",
    "task_outbox",
)
# Tables the pack writes, in foreign-key order, with the ORDER BY used to read them back.
PG_PACK_TABLES = (
    "workflows",
    "runs",
    "tasks",
    "task_attempts",
    "finetune_jobs",
    "embedding_jobs",
)
PG_ORDER = {
    "workflows": "id",
    "runs": "id",
    "tasks": "id",
    "task_attempts": "id",
    "finetune_jobs": "id",
    "embedding_jobs": "id",
}
CH_PACK_TABLES = ("spans", "llm_calls", "retrievals", "eval_events")
CH_TTL_TABLES = ("spans", "llm_calls", "retrievals")
CH_ORDER = {
    "spans": "trace_id, span_id",
    "llm_calls": "trace_id, span_id",
    "retrievals": "trace_id, span_id",
    "eval_events": "example_id, scorer",
}

# Insert column lists (the allowlist). `spans.duration_ms` is MATERIALIZED, so it is never
# inserted.
PG_INSERT_COLUMNS: dict[str, tuple[str, ...]] = {
    "workflows": ("id", "name", "version", "spec", "registered_at", "registered_by"),
    "runs": (
        "id",
        "workflow_id",
        "status",
        "input",
        "output",
        "error",
        "submitted_at",
        "started_at",
        "finished_at",
        "submitted_by",
        "metadata",
        "trace_id",
    ),
    "tasks": ("id", "run_id", "node_id", "status", "input", "output", "attempts"),
    "task_attempts": (
        "id",
        "task_id",
        "attempt_number",
        "worker_id",
        "status",
        "started_at",
        "finished_at",
        "error",
        "span_id",
    ),
    "finetune_jobs": (
        "id",
        "run_id",
        "status",
        "train_split",
        "eval_split",
        "corpus_alias",
        "failures",
        "triplets",
        "before_recall",
        "after_recall",
        "outcome",
        "error",
        "created_at",
        "updated_at",
    ),
    "embedding_jobs": (
        "id",
        "finetune_job_id",
        "base_model",
        "status",
        "config",
        "triplets_count",
        "metrics",
        "artifact_uri",
        "created_at",
        "promoted_at",
    ),
}
CH_INSERT_COLUMNS: dict[str, tuple[str, ...]] = {
    "spans": (
        "trace_id",
        "span_id",
        "parent_span_id",
        "run_id",
        "task_id",
        "attempt_number",
        "name",
        "kind",
        "start_time",
        "end_time",
        "status",
        "status_message",
        "service_name",
        "worker_id",
        "attributes",
    ),
    "llm_calls": (
        "trace_id",
        "span_id",
        "run_id",
        "provider",
        "model",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost_usd",
        "start_time",
        "duration_ms",
        "status",
        "prompt_uri",
        "completion_uri",
    ),
    "retrievals": (
        "trace_id",
        "span_id",
        "run_id",
        "query",
        "query_embedding",
        "retriever",
        "top_k",
        "results",
        "gold_passage_id",
        "recall_at_k",
        "start_time",
        "duration_ms",
    ),
    "eval_events": (
        "eval_id",
        "example_id",
        "run_id",
        "scorer",
        "score",
        "passed",
        "details",
        "timestamp",
    ),
}
# Columns whose values are instants: restore_expect carries an offset in ms for them.
PG_TIME_COLUMNS = {
    "workflows": ("registered_at",),
    "runs": ("submitted_at", "started_at", "finished_at"),
    "task_attempts": ("started_at", "finished_at"),
    "finetune_jobs": ("created_at", "updated_at"),
    "embedding_jobs": ("created_at", "promoted_at"),
}
CH_TIME_COLUMNS = {
    "spans": ("start_time", "end_time"),
    "llm_calls": ("start_time",),
    "retrievals": ("start_time",),
    "eval_events": ("timestamp",),
}
PG_JSON_COLUMNS = {
    "workflows": ("spec",),
    "runs": ("input", "output", "error", "metadata"),
    "tasks": ("input", "output"),
    "task_attempts": ("error",),
    "embedding_jobs": ("config", "metrics"),
}
PG_FLOAT_COLUMNS = {"finetune_jobs": ("before_recall", "after_recall")}
CH_FLOAT64_COLUMNS = {"eval_events": ("score",)}
CH_DECIMAL_COLUMNS = {"llm_calls": ("cost_usd",)}
PG_UNTOUCHED_TABLES = tuple(t for t in PG_APP_TABLES if t not in PG_PACK_TABLES)
CH_FLOAT32_COLUMNS = {"retrievals": ("query_embedding",)}

# system.columns (name, type) of the four fixture tables, in column order, as created by
# migrations/clickhouse/202606150001_initial_schema.sql. A unit test pins this to the file.
CH_SCHEMA: dict[str, tuple[tuple[str, str], ...]] = {
    "spans": (
        ("trace_id", "String"),
        ("span_id", "String"),
        ("parent_span_id", "String"),
        ("run_id", "String"),
        ("task_id", "String"),
        ("attempt_number", "UInt32"),
        ("name", "LowCardinality(String)"),
        ("kind", "LowCardinality(String)"),
        ("start_time", "DateTime64(9, 'UTC')"),
        ("end_time", "DateTime64(9, 'UTC')"),
        ("duration_ms", "UInt32"),
        ("status", "LowCardinality(String)"),
        ("status_message", "String"),
        ("service_name", "LowCardinality(String)"),
        ("worker_id", "String"),
        ("attributes", "Map(String, String)"),
    ),
    "llm_calls": (
        ("trace_id", "String"),
        ("span_id", "String"),
        ("run_id", "String"),
        ("provider", "LowCardinality(String)"),
        ("model", "LowCardinality(String)"),
        ("prompt_tokens", "UInt32"),
        ("completion_tokens", "UInt32"),
        ("total_tokens", "UInt32"),
        ("cost_usd", "Decimal(10, 6)"),
        ("start_time", "DateTime64(9, 'UTC')"),
        ("duration_ms", "UInt32"),
        ("status", "LowCardinality(String)"),
        ("prompt_uri", "String"),
        ("completion_uri", "String"),
    ),
    "retrievals": (
        ("trace_id", "String"),
        ("span_id", "String"),
        ("run_id", "String"),
        ("query", "String"),
        ("query_embedding", "Array(Float32)"),
        ("retriever", "LowCardinality(String)"),
        ("top_k", "UInt32"),
        ("results", "Array(Tuple(passage_id String, score Float32, rank UInt32))"),
        ("gold_passage_id", "String"),
        ("recall_at_k", "UInt8"),
        ("start_time", "DateTime64(9, 'UTC')"),
        ("duration_ms", "UInt32"),
    ),
    "eval_events": (
        ("eval_id", "String"),
        ("example_id", "String"),
        ("run_id", "String"),
        ("scorer", "LowCardinality(String)"),
        ("score", "Float64"),
        ("passed", "UInt8"),
        ("details", "String"),
        ("timestamp", "DateTime64(9, 'UTC')"),
    ),
}

# Flat rows, grouped by the caller: the check must not depend on how a server serialises tuples.
CH_SCHEMA_SQL = """
SELECT table, position, name, type FROM system.columns
WHERE database = 'default' AND table IN ('spans','llm_calls','retrievals','eval_events')
ORDER BY table, position
"""


def parse_ch_migration(text: str) -> dict[str, tuple[tuple[str, str], ...]]:
    """(name, type) per column of each CREATE TABLE in the ClickHouse migration file."""
    out: dict[str, tuple[tuple[str, str], ...]] = {}
    for match in re.finditer(
        r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\) ENGINE", text, re.DOTALL
    ):
        columns: list[tuple[str, str]] = []
        body = match.group(2)
        depth, current, parts = 0, "", []
        for ch in body:
            depth += ch == "("
            depth -= ch == ")"
            if ch == "," and depth == 0:
                parts.append(current)
                current = ""
            else:
                current += ch
        parts.append(current)
        for part in parts:
            tokens = " ".join(part.split())
            if not tokens:
                continue
            name, _, rest = tokens.partition(" ")
            rest = re.split(r" (?:DEFAULT|MATERIALIZED) ", rest, maxsplit=1)[0]
            columns.append((name, rest.strip()))
        out[match.group(1)] = tuple(columns)
    return out
