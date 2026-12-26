# Data Model

## Postgres (control plane)

### `workflows`

Registered workflow definitions. Versioned. The orchestrator never executes the code; this table stores the materialized DAG.

```sql
CREATE TABLE workflows (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name            TEXT NOT NULL,
  version         INT NOT NULL,
  spec            JSONB NOT NULL,
  registered_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  registered_by   TEXT NOT NULL,
  UNIQUE (name, version)
);
CREATE INDEX workflows_name_idx ON workflows (name);
```

`spec` shape:

```json
{
  "nodes": [
    {"id": "search", "handler": "deep_research.search", "retry": {"max": 3, "backoff": "exponential"}},
    {"id": "read",   "handler": "deep_research.read",   "depends_on": ["search"]}
  ],
  "entry": "search",
  "timeout_seconds": 300
}
```

### `runs`

Workflow run instances.

```sql
CREATE TYPE run_status AS ENUM ('pending', 'running', 'succeeded', 'failed', 'cancelled');

CREATE TABLE runs (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  workflow_id     UUID NOT NULL REFERENCES workflows(id),
  status          run_status NOT NULL DEFAULT 'pending',
  input           JSONB NOT NULL,
  output          JSONB,
  error           JSONB,
  submitted_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  started_at      TIMESTAMPTZ,
  finished_at     TIMESTAMPTZ,
  submitted_by    TEXT NOT NULL,
  metadata        JSONB NOT NULL DEFAULT '{}'::jsonb,
  trace_id        TEXT NOT NULL
);
CREATE INDEX runs_workflow_idx ON runs (workflow_id, submitted_at DESC);
CREATE INDEX runs_status_idx   ON runs (status) WHERE status IN ('pending', 'running');
```

### `tasks`

Logical task instances within a run. One row per `(run, node)`.

```sql
CREATE TYPE task_status AS ENUM ('pending', 'ready', 'running', 'succeeded', 'failed', 'cancelled', 'dead');

CREATE TABLE tasks (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id          UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  node_id         TEXT NOT NULL,
  status          task_status NOT NULL DEFAULT 'pending',
  input           JSONB NOT NULL,
  output          JSONB,
  attempts        INT NOT NULL DEFAULT 0,
  attempt         INT NOT NULL DEFAULT 1,
  claimed_by      UUID REFERENCES workers(id),
  lease_expires_at TIMESTAMPTZ,
  UNIQUE (run_id, node_id)
);
CREATE INDEX tasks_run_idx    ON tasks (run_id);
CREATE INDEX tasks_status_idx ON tasks (status) WHERE status IN ('ready', 'running');
CREATE INDEX tasks_lease_idx ON tasks (lease_expires_at) WHERE status = 'running';
CREATE INDEX tasks_claimed_by_idx ON tasks (claimed_by) WHERE claimed_by IS NOT NULL;
```

`attempt` is the current dispatch number, also used in the task envelope and outbox key.
It advances on recovery and on unclaimed redispatch. `attempts` counts completed or expired
executions. A ready task taking a lease becomes running and records the owning worker and expiry.
`claimed_by` is set only while the task is running. Its foreign key is immediate and has no
cascade, so a worker that owns a claim cannot be deleted, and a claim by a worker with no row
is refused. Completions and checkpoints are accepted only for the current `attempt` and, on a
claimed task, only from `claimed_by`.

### `task_attempts`

Each claimed execution gets a running row. Completion fills in that row, including the
finish time and result status. An expired execution is recorded as failed, and cancelling
the run closes a running row as cancelled. Legacy completions can still insert a row directly.

```sql
CREATE TABLE task_attempts (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  task_id         UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  attempt_number  INT NOT NULL,
  worker_id       UUID NOT NULL,
  status          task_status NOT NULL,
  started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at     TIMESTAMPTZ,
  error           JSONB,
  span_id         TEXT,
  UNIQUE (task_id, attempt_number)
);
CREATE INDEX task_attempts_task_idx ON task_attempts (task_id);
```

### `checkpoints`

Per-task durable state for long-running tasks. Opaque bytes; semantics are owned by the task handler.

```sql
CREATE TABLE checkpoints (
  task_id     UUID PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
  state       BYTEA NOT NULL,
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX checkpoints_updated_at_idx ON checkpoints (updated_at, task_id);
```

### `dead_letter_queue`

In enforce mode, the sweeper parks tasks that exhaust their execution or unclaimed
redispatch budget. It writes the dead-letter row, dead task status, and failed run in
one transaction. The row records the reason and final dispatch attempt number.

```sql
CREATE TABLE dead_letter_queue (
  task_id      UUID PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
  reason       TEXT NOT NULL,
  context      JSONB NOT NULL,
  parked_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  replayed_at  TIMESTAMPTZ
);
CREATE INDEX dlq_parked_idx ON dead_letter_queue (parked_at DESC);
```

### `workers`

Registered workers and heartbeats.

```sql
CREATE TABLE workers (
  id              UUID PRIMARY KEY,
  pool            TEXT NOT NULL,
  capabilities    JSONB NOT NULL,
  registered_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_heartbeat  TIMESTAMPTZ NOT NULL DEFAULT now(),
  status          TEXT NOT NULL
);
CREATE INDEX workers_pool_idx ON workers (pool, status);
```

### `datasets`

Eval datasets, versioned, content-hashed.

```sql
CREATE TABLE datasets (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name            TEXT NOT NULL,
  version         INT NOT NULL,
  description     TEXT,
  examples_uri    TEXT NOT NULL,
  content_hash    TEXT NOT NULL,
  size            INT NOT NULL,
  registered_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (name, version)
);
```

### `evals`

Eval run instances. Each eval is itself a Helix workflow.

```sql
CREATE TABLE evals (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  workflow_id     UUID NOT NULL REFERENCES workflows(id),
  dataset_id      UUID NOT NULL REFERENCES datasets(id),
  scorer          TEXT NOT NULL,
  status          run_status NOT NULL DEFAULT 'pending',
  results         JSONB,
  started_at      TIMESTAMPTZ,
  finished_at     TIMESTAMPTZ
);
CREATE INDEX evals_workflow_idx ON evals (workflow_id);
```

`results` shape:

```json
{
  "mean": 0.6342,
  "ci_low": 0.6188,
  "ci_high": 0.6493,
  "n": 1000,
  "per_example_uri": "s3://helix-evals/<eval_id>/results.jsonl"
}
```

### `embedding_jobs`

State of fine-tune jobs.

```sql
CREATE TYPE embedding_job_status AS ENUM (
  'queued', 'mining', 'training', 'evaluating', 'promoted', 'archived', 'failed',
  'no_failures', 'no_triplets', 'done'
);
-- Finalizing a finetune task (S1.5) writes only promoted, archived and failed. no_failures and
-- no_triplets are finetune_jobs outcomes (the embedding job is archived); no_failures,
-- no_triplets and done remain valid values for rows written earlier.

CREATE TABLE embedding_jobs (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  base_model      TEXT NOT NULL,
  status          embedding_job_status NOT NULL DEFAULT 'queued',
  config          JSONB NOT NULL,
  triplets_count  INT,
  metrics         JSONB,
  artifact_uri    TEXT,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  promoted_at     TIMESTAMPTZ
);
```

`config` shape:

```json
{
  "lookback_days": 7,
  "lr": 2e-5,
  "batch_size": 64,
  "epochs": 3,
  "loss": "info_nce",
  "negatives_per_query": 4
}
```

`metrics` shape (written by the orchestrator when a worker's `finetune_job` task completes;
the promotion gate is S3.1, its regression budget S3.2, canary reuse accounting S3.3):

```json
{
  "before": {"mean": 0.253},
  "after":  {"mean": 0.343},
  "gate": {
    "rule": "n >= min_n and paired (1 - alpha) CI low > min_effect and improved > regressed with two-sided sign-test p < alpha and Hit->Miss questions within max_hit_to_miss (overall and per signature; unset means no budget)",
    "alpha": 0.1, "min_n": 30, "min_effect": 0.0,
    "max_hit_to_miss": null, "max_hit_to_miss_per_signature": {},
    "hit_to_miss": [{"question_id": "q17", "signature": "lexical_only"}],
    "checks": {"min_n": true, "ci_low_gt_min_effect": true, "sign_test": true, "regression_budget": true},
    "passed": true,
    "canary_uses": 3, "max_canary_uses": 5, "canary_reuse_exceeded": false,
    "canary_sha256": "9f2c…"
  },
  "paired": {
    "mean": 0.0905, "ci_low": 0.0229, "ci_high": 0.1624, "p_le_0": 0.0126, "n": 51,
    "sign_test_p": 0.0414, "improved": 15, "regressed": 5, "unchanged": 31,
    "miss_to_hit": 8, "hit_to_miss": 4
  },
  "deltas": [0.0, 0.3333, 0.0]
}
```

`deltas` holds each canary question's after − before recall@10, in canary order.
`gate.hit_to_miss` lists the canary questions that found gold before and none after, each with
the `classify()` failure signature of its after-arm miss (`lexical_only` or `semantic_mismatch`:
no gold doc was retrieved, so the other two cannot occur); the regression budget counts them.
`gate.canary_uses` counts the candidates this canary has judged, this job included: the
orchestrator counts earlier `finetune_jobs` with the same `eval_split` that did not end
`no_failures`, `no_triplets` or `failed` before the gate (in-flight jobs count, and a failed job
counts when its embedding job reached `evaluating`, i.e. is still `evaluating` or is `failed` with
`metrics.reached_evaluating = true`; creation is serialized per eval split by a
transaction-scoped advisory lock, so jobs created at the same instant count each other), and the CLI counts earlier jobs in its SQLite store whose `gate.canary_sha256`
matches. `canary_reuse_exceeded` is `canary_uses > max_canary_uses`, `null` when the worker got
no count (an older orchestrator). It is a warning only and never changes `passed` or the outcome.
`canary_sha256` is the canary file's sha256, so jobs on one split name that judged different
files can be told apart.
`reason` (`canary_too_small`, `regression_budget`, `not_significant` or `no_artifact_store`)
is present when a candidate was archived for one. A job that ended before the canary (`no_failures`, `no_triplets`) has only
the two means, at 0. The CLI's SQLite store keeps the full per-arm CIs (`mean`, `std`, `ci_low`,
`ci_high`, `n`) and `delta_mean` as well. `finetune_jobs` has no metrics column: the decision
lives in its linked `embedding_jobs` row.

### `failure_cases`

Mined retrieval failures.

```sql
CREATE TABLE failure_cases (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  span_id         TEXT NOT NULL,
  run_id          UUID REFERENCES runs(id) ON DELETE SET NULL,
  query           TEXT NOT NULL,
  gold_passage_id TEXT NOT NULL,
  retrieved_top_k JSONB NOT NULL,
  signature       TEXT NOT NULL,
  mined_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX failure_cases_signature_idx ON failure_cases (signature);
CREATE INDEX failure_cases_mined_idx     ON failure_cases (mined_at DESC);
```

`retrieved_top_k` shape:

```json
[
  {"passage_id": "arxiv:2310.12345#sec3", "score": 0.81, "rank": 1},
  {"passage_id": "arxiv:2401.99999#abs",  "score": 0.79, "rank": 2}
]
```

## ClickHouse (telemetry)

### `spans`

OTel spans. Partitioned by day, ordered by `(trace_id, start_time, span_id)`.

```sql
CREATE TABLE spans (
  trace_id        String,
  span_id         String,
  parent_span_id  String,
  run_id          String,
  task_id         String,
  attempt_number  UInt32,
  name            LowCardinality(String),
  kind            LowCardinality(String),
  start_time      DateTime64(9),
  end_time        DateTime64(9),
  duration_ms     UInt32 MATERIALIZED toUInt32((toUnixTimestamp64Nano(end_time) - toUnixTimestamp64Nano(start_time)) / 1000000),
  status          LowCardinality(String),
  status_message  String,
  service_name    LowCardinality(String),
  worker_id       String,
  attributes      Map(String, String),
  events          Array(Tuple(timestamp DateTime64(9), name String, attributes Map(String, String)))
) ENGINE = MergeTree
PARTITION BY toYYYYMMDD(start_time)
ORDER BY (trace_id, start_time, span_id)
TTL toStartOfDay(start_time) + INTERVAL 90 DAY;
```

`kind` values: `llm`, `tool`, `retrieval`, `workflow`, `internal`.

### `llm_calls`

Materialized denormalization of `spans WHERE kind = 'llm'` for fast cost and latency queries.

```sql
CREATE TABLE llm_calls (
  trace_id           String,
  span_id            String,
  run_id             String,
  provider           LowCardinality(String),
  model              LowCardinality(String),
  prompt_tokens      UInt32,
  completion_tokens  UInt32,
  total_tokens       UInt32,
  cost_usd           Decimal(10, 6),
  start_time         DateTime64(9),
  duration_ms        UInt32,
  status             LowCardinality(String),
  prompt_uri         String,
  completion_uri     String
) ENGINE = MergeTree
PARTITION BY toYYYYMMDD(start_time)
ORDER BY (run_id, start_time);
```

### `retrievals`

Retrieval events. The miner reads from here.

```sql
CREATE TABLE retrievals (
  trace_id         String,
  span_id          String,
  run_id           String,
  query            String,
  query_embedding  Array(Float32),
  retriever        LowCardinality(String),
  top_k            UInt32,
  results          Array(Tuple(passage_id String, score Float32, rank UInt32)),
  gold_passage_id  String DEFAULT '',
  recall_at_k      UInt8 DEFAULT 0,
  start_time       DateTime64(9),
  duration_ms      UInt32
) ENGINE = MergeTree
PARTITION BY toYYYYMMDD(start_time)
ORDER BY (run_id, start_time);
```

`retriever` values: `dense`, `sparse`, `hybrid`, `reranked`.

### `eval_events`

Per-example eval outcomes.

```sql
CREATE TABLE eval_events (
  eval_id      String,
  example_id   String,
  run_id       String,
  scorer       LowCardinality(String),
  score        Float64,
  passed       UInt8,
  details      String,
  timestamp    DateTime64(9)
) ENGINE = MergeTree
PARTITION BY toYYYYMMDD(timestamp)
ORDER BY (eval_id, example_id);
```

Eval events are written synchronously (not via the async OTel queue) because we cannot lose evaluation outcomes.

## Qdrant (vector store)

### Collections

Two collection roles, with an alias indirection for atomic swap on promotion.

**`corpus.base`** — vectors from the base embedding model.

- Vector size: 768 (Nomic Embed v1.5)
- Distance: Cosine
- HNSW: `m=16`, `ef_construct=200`
- Payload schema:
  - `doc_id: keyword`
  - `chunk_id: keyword`
  - `source: keyword` (e.g., `arxiv`, `bright`, `wikipedia`)
  - `section: keyword`
  - `text: text` (indexed for BM25 hybrid)
  - `published_at: datetime`

**`corpus.candidate.<checkpoint_id>`** holds vectors from one fine-tune execution. Each worker execution uses a checkpoint ID of `<job_id>.<execution_id>`, including overlapping deliveries of the same task attempt. The local CLI uses the job ID.

- Every point records `alias` and `indexed_at` for pruning and `checkpoint_uri` for serving. The worker uploads `s3://helix-blobs/artifacts/<checkpoint_id>.tar.gz` and serving caches it under `HELIX_MODELS_DIR/serving/<checkpoint_id>`. Older `artifacts/<job_id>.tar.gz` manifests remain loadable. Local CLI promotions point to a checkpoint directory under `HELIX_MODELS_DIR` or `--models-dir`. Promotion requires a loadable checkpoint.

### Alias

```
corpus.active → corpus.base       (initial state)
corpus.active → corpus.candidate.<checkpoint_id>   (after promotion)
```

Promotion is a single Qdrant API call. The retriever resolves `corpus.active` to its concrete collection (cached for 60 s), picks the query embedder from that collection's manifest (base model when a non-candidate collection has none; a candidate without one is an error), and searches the concrete collection, so the query vector always matches the vector space it searches.

### Filter shape

Reads typically filter on `source` and optionally `published_at`. Indexed payload fields enable fast filtered ANN.

## Event schemas (NATS)

### `helix.tasks.dispatch.<pool>`

Published by the orchestrator to `HELIX_TASKS` and consumed by workers in the target pool.
Limits retention keeps acknowledged messages until they expire or are evicted. Postgres keeps
the latest outbox envelope for live tasks so the lease sweeper can recover removed deliveries.

```json
{
  "task_id": "uuid",
  "run_id": "uuid",
  "workflow_name": "deep_research",
  "workflow_version": 3,
  "node_id": "search",
  "input": {},
  "attempt_number": 1,
  "replay_token": null,
  "trace_id": "...",
  "deadline": "2026-05-20T18:30:00Z"
}
```

Workers report task results to the orchestrator through the gRPC `CompleteTask` call.
See the [gRPC API](api.md#orchestrator-service) for the completion contract.

### `helix.events.heartbeat`

Published by workers every 5 seconds.

```json
{
  "worker_id": "uuid",
  "pool": "deep_research",
  "in_flight": 3,
  "capacity": 8,
  "timestamp": "..."
}
```

### `helix.events.checkpoint`

Published by workers when a task emits a checkpoint.

```json
{
  "task_id": "uuid",
  "attempt_number": 1,
  "checkpoint_size_bytes": 4096,
  "timestamp": "..."
}
```

## Dataset format

Every eval dataset is a JSONL file with one example per line:

```json
{
  "id": "hotpotqa_dev_001",
  "input": {"question": "..."},
  "expected_output": {"answer": "...", "supporting_facts": [{"doc": "...", "sent": 3}]},
  "metadata": {"hops": 2, "type": "comparison"}
}
```

Stored in MinIO at `s3://helix-datasets/<name>/<version>/examples.jsonl`. Registered in the `datasets` table with a SHA-256 `content_hash` for integrity. Re-uploading the same content under a new version is allowed but flagged in the registration log.

## Trace payload storage (MinIO)

LLM prompts, completions, and tool outputs over 32 KB are stored in MinIO under:

```
s3://helix-blobs/<yyyy>/<mm>/<dd>/<span_id>.bin
```

Spans reference these blobs via the `prompt_uri` and `completion_uri` columns in `llm_calls` (or analogous fields in the parent `spans` row's attributes map for tool calls).

Blobs are content-hashed; deduplication is opportunistic (identical prompts map to the same blob).

## Data retention

- ClickHouse expires `spans`, `llm_calls` and `retrievals` at the start of the UTC day
  90 days after `start_time` by default. Background merges apply the TTL. The collector
  keeps existing table TTLs and sets the LLM and retrieval defaults without rewriting old
  parts. The [upgrade procedure](../infra/helm/README.md#s54a-retention-upgrade) covers catch-up.
  `eval_events` has no TTL.
- Postgres deletes checkpoints once both the checkpoint and the completion of its terminal
  task's run are older than seven days. A published outbox row ages from `published_at`.
  The latest envelope of a live task stays available for recovery, and unpublished envelopes
  remain queued. Worker records age from their last heartbeat and are eligible after seven
  days only if no task references them as its current owner. Once leases exist, worker pruning
  requires a validated, immediate foreign key from `tasks.claimed_by` to `workers.id`. Without
  it the janitor keeps every worker row and logs a warning on each pass.
  `runs`, `tasks` and task attempt history are retained.
- MinIO expires span blobs 90 days after upload when the key starts with `2`, the first
  digit of the year in a dated span key, and the object has the
  `helix-retention=span-payload` tag. Untagged blobs and everything under `artifacts/`
  are outside the Helix rule.

## Migration policy

- Migrations live in `migrations/` named `<YYYYMMDDHHMM>_<description>.up.sql`. The orchestrator applies them at startup with golang-migrate, whose file source silently ignores any other name; `cmd/orchestrator` `TestMigrationFilenames` enforces the convention.
- golang-migrate records the applied version in `schema_migrations` (one row). A database whose migrations were applied by hand (e.g. `psql -f`) has no such row, so the orchestrator would re-run the first migration and fail with `dirty=true`. Baseline it once to the newest migration that was applied by hand (here, all four):

  ```sql
  CREATE TABLE IF NOT EXISTS schema_migrations (version bigint NOT NULL PRIMARY KEY, dirty boolean NOT NULL);
  TRUNCATE schema_migrations;
  INSERT INTO schema_migrations (version, dirty) VALUES (202612150001, false);
  ```

  The `TRUNCATE` also clears a `dirty` row left by a failed startup. If only some migrations were applied, use the version of the last one applied; the orchestrator applies the rest.
- Up-only. We do not write down migrations. Reverting a schema change requires writing a forward migration that undoes it.
- ClickHouse migrations use `ON CLUSTER` clauses gated by a Helm value (single-node dev does not need them).
- Every breaking schema change bumps the workflow spec version that depends on it.
