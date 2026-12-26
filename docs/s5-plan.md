# S5 plan: durable dispatch, cancel propagation, retention

> Status: **proposal, needs maintainer sign-off** (AGENTS.md "How the maintainer works with
> agents": schema, proto, event-bus and public API changes are plan-first). Nothing here is
> implemented. All `file:line` refer to `origin/master` 304d906 unless marked **PR26** (head
> bc59bab, open: "Finalize finetune tasks from stored linkage in one transaction (S1.5)").

## 0. What is true today

| Fact | Where |
|---|---|
| Run/job rows commit, *then* the task is published; a publish failure returns 500 with the rows kept, a lost response invites a duplicate POST | `internal/api/handler.go:292-323`, `:883-908`; `docs/api.md:127-132` |
| Tasks are inserted `ready` and jump straight to terminal; nothing ever writes `running`, so Postgres cannot tell queued from executing | `internal/store/pg.go:101`, `:478` |
| No lease, owner or attempt counter on `tasks`; `attempt_number` is always 1 | `migrations/202606150001_initial_schema.up.sql:43-52`; `handler.go:309`, `:898` |
| `RegisterWorker` returns a 30 s lease nobody uses; heartbeats only touch `workers.last_heartbeat` and report `in_flight=0` | `pg.go:404-408`, `:412-421`; `worker/helix/runtime/remote_engine.py:186-193` |
| Worker acks before running (S5.1 changes this) | `remote_engine.py:172-173` |
| Redis sentinel TTL is 300 s, far shorter than a finetune fit | `worker/helix/runtime/idempotency.py:36` |
| A failed `CompleteTask` RPC is logged and dropped | `remote_engine.py:305-311` |
| `dead_letter_queue` exists and is never written | `initial_schema.up.sql:82-89` |
| Job projections are finalized after `CompleteTask` commits; a failure leaves both jobs in flight, "durable reconciliation is S5.2" | **PR26** `internal/grpc/server.go:162-173`, `internal/store/finalize.go:239-240` |
| `FinalizeFinetuneJob` is idempotent: it writes only an in-flight finetune job, follows the run lock order, and needs only the task id, status and output | **PR26** `finalize.go:13-16`, `:241-281` |
| Cancel marks rows only; a running worker keeps going, and the finetune worker can still swap `corpus.active` after its job was cancelled | `docs/api.md:133-134`; `worker/helix/rag/promotion/promote.py:532` |
| Proto has no cancel or lease fields | `proto/helix/v1/orchestrator.proto:1-45`, `types.proto:1-27` |
| `HELIX_TASKS` is created with name and subjects only (limits retention, no MaxAge/MaxBytes, acked messages kept forever); an existing stream is never updated | `internal/dispatch/nats.go:54-61` |
| `SubscribeCompletions` has no caller; its subject is in no stream, so calling it would fail | `nats.go:26-27`, `:81-115` (only definition in repo) |
| Only `spans` has a TTL (90 d); `llm_calls`, `retrievals`, `eval_events` have none; DDL is `CREATE IF NOT EXISTS` only, so a TTL added there never reaches an existing table | `internal/clickhouse/schema.go:36`, `:39-87`; `migrations/clickhouse/202606150001_initial_schema.sql:29` |
| Postgres has no retention; `RegisterWorker` inserts a new `workers` row per process start | `pg.go:394-399` |
| Orchestrator runs 2-6 replicas in prod, so any background loop must be multi-replica safe | `infra/helm/helix/values-prod.yaml:5`, `:13-16` |

## 1. Assumptions about S5.1 (implemented elsewhere, no schema/proto change)

1. The worker acks the JetStream message only after `CompleteTask` returns (any disposition), or
   after a permanent failure (unknown workflow). A crash leaves it unacked.
2. In-flight work is bounded by a semaphore sized from `max_concurrency` (`remote_engine.py:135`).
3. Long tasks keep the message alive (`msg.in_progress()` on a timer) so the default 30 s ack wait
   does not redeliver a multi-hour fit. If S5.1 does not do this, a second worker re-runs the fit
   once the 300 s sentinel expires; S5.2's claim closes that hole either way.
4. Consumer name `worker-<pool>` (`remote_engine.py:165`), `TaskEnvelope` and the sentinel are unchanged.
   A redelivery whose sentinel is `done` is acked without re-reporting, so a lost `CompleteTask`
   leaves the task non-terminal until S5.2's lease expiry recovers it.

If any of these is wrong, S5.2b's rollout gate (below) changes, not its design.

## 2. S5.2 — outbox, task leases, projection recovery

Three sub-slices, shippable in this order.

### S5.2a — reconcile job projections (no schema, no proto)

Implemented by the orchestrator using `internal/store/reconcile.go` and the shared finalizer.

An orchestrator loop (every 30 s) re-runs PR26's finalizer from what `CompleteTask` already
committed in the same transaction as the task status (`pg.go:477-480` stores status and output):

```sql
SELECT t.id, fj.id, fj.created_at
FROM   finetune_jobs fj
JOIN   runs r ON r.id = fj.run_id
JOIN   tasks t ON t.run_id = r.id AND t.node_id = 'root'
WHERE  fj.status IN ('pending','mining','training','promoting')
  AND  t.status IN ('succeeded','failed','dead')
  AND  r.status <> 'cancelled'
  AND  r.finished_at < now() - interval '1 minute'
ORDER  BY fj.created_at, fj.id
LIMIT  50;
```

Treat the query as a candidate scan. Advance a cursor over `(fj.created_at, fj.id)` between
batches and wrap at the end so repeated failures cannot block later jobs. Close the result set
before calling the finalizer. Each pass has a 20-second deadline, with up to two seconds per
candidate, and the orchestrator cancels and joins the loop before closing the store.
Inline completion and reconciliation use the same committed
`tasks.output` JSONB and task status, with `dead` mapped to `failed`. PostgreSQL may normalize
numeric spellings in JSONB, so both paths validate the stored representation. Existing terminal
projections are left alone.
Replicas need no coordination: the finalizer writes only an in-flight job and takes locks in the
standard order. Cancelled runs never match (their tasks are `cancelled`). The existing
`finetune_jobs_status_idx` (`202606160001_finetune_jobs.up.sql:21`) serves the scan.

Tests (store integration, real Postgres): inline finalize fails (inject an error after
`CompleteTask`), the loop finalizes both jobs; reconciled result equals the inline result for the
same output, including duplicate keys and large counts (JSONB keeps the last duplicate, as Go does,
PR26 `finalize.go:113-116`); two concurrent loops write once; a cancelled job is untouched.

### S5.2b — transactional outbox (migration, API behaviour change)

Migration `202612240001_task_outbox.up.sql`:

```sql
CREATE TABLE task_outbox (
  id               BIGSERIAL PRIMARY KEY,
  task_id          UUID NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  attempt_number   INT  NOT NULL,
  pool             TEXT NOT NULL,
  envelope         BYTEA NOT NULL,          -- marshalled helix.v1.TaskEnvelope
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  published_at     TIMESTAMPTZ,
  publish_attempts INT NOT NULL DEFAULT 0,
  last_error       TEXT,
  UNIQUE (task_id, attempt_number)
);
CREATE INDEX task_outbox_unpublished_idx ON task_outbox (id) WHERE published_at IS NULL;

ALTER TABLE runs ADD COLUMN idempotency_key TEXT;
CREATE UNIQUE INDEX runs_idempotency_key_idx ON runs (submitted_by, idempotency_key)
  WHERE idempotency_key IS NOT NULL;
```

- `CreateRun` and `SubmitFinetuneJob` insert the outbox row inside their existing transaction
  (`insertRun`, `pg.go:71-119`). The handler then publishes inline as a fast path and marks the row
  published; if that fails it still returns **201**, because the relay will deliver.
- Relay loop per replica, every 1 s: `SELECT … WHERE published_at IS NULL ORDER BY id LIMIT 100
  FOR UPDATE SKIP LOCKED`, publish with header `Nats-Msg-Id: <task_id>:<attempt>`, set
  `published_at`. JetStream's duplicate window (2 min default, set explicitly in S5.4b) drops the
  inline-plus-relay double publish.
- Optional `Idempotency-Key` header on `POST /api/v1/runs` and `POST /api/v1/finetune-jobs`: a
  repeat with the same key returns the original run/job (200) and creates nothing, so a retried
  finetune POST no longer costs a canary use. No key, no change.
- `PublishTaskEnvelope` gains a msg-id parameter (`nats.go:68-79`); the `Publisher` interface
  changes, internal only.

Tests: publish fails then relay delivers exactly one message (msg-id dedupe, testcontainers NATS);
crash between commit and inline publish; two relays, one publish per row; same key twice returns
the same job and one canary count; different `submitted_by`, same key, two jobs.

### S5.2c — task leases and sweeper (migration + proto)

Migration `202612240002_task_leases.up.sql`:

```sql
ALTER TABLE tasks
  ADD COLUMN attempt          INT NOT NULL DEFAULT 1,
  ADD COLUMN claimed_by       UUID,
  ADD COLUMN lease_expires_at TIMESTAMPTZ;
CREATE INDEX tasks_lease_idx ON tasks (lease_expires_at) WHERE status = 'running';
```

Proto (additive; regenerate `gen/go/helix/v1` and `worker/helix/v1`):

```proto
// types.proto
message TaskRef { optional string task_id = 1; optional int32 attempt_number = 2; }

// orchestrator.proto
rpc ClaimTask(ClaimTaskRequest) returns (ClaimTaskResponse);
message ClaimTaskRequest  { optional string task_id = 1; optional int32 attempt_number = 2; optional string worker_id = 3; }
message ClaimTaskResponse { optional string disposition = 1; /* granted|held|superseded */ optional int32 lease_seconds = 2; }
message HeartbeatRequest  { /* 1-3 unchanged */ repeated TaskRef in_flight_tasks = 4; }
```

- **Claim** (worker, before running the handler): under `lockRunAndTask`. A non-live run or a
  stale attempt returns `superseded` (ack and drop). Only a `ready` task can take a new owner.
  Set `status='running'`, `claimed_by`, and a 30 s lease, and insert the attempt row with
  `started_at`. The current owner can renew a live lease for the same attempt. Other claims
  against a running task return `held` (nak with delay), including when its lease is expired.
  Only the sweeper can recover an expired attempt. It advances the attempt before a new
  worker can claim; a claim cannot transfer or revive the expired lease.
- **Renew**: each heartbeat (10 s) runs one `UPDATE tasks SET lease_expires_at = now()+30s WHERE
  claimed_by = $worker AND (id, attempt) IN (…) AND status = 'running'`.
- **CompleteTask** accepts only `result.attempt_number = tasks.attempt`; older attempts are
  `superseded`. Upserts the claim row's `task_attempts` instead of `ON CONFLICT DO NOTHING`
  (`pg.go:466-475`).
- **Sweeper** (every 10 s): scan candidate IDs without taking task locks. For each candidate,
  lock the run first and then the task, skipping busy rows in that order. Revalidate run status,
  task status, attempt and expiry under the locks before writing. An expired `running` task gets `attempt+1`,
  back to `ready`, a new outbox row. Past `max_attempts` (D4) it becomes `dead` with a
  `dead_letter_queue` row and the run fails; S5.2a then fails the job projections. A `ready` task
  whose latest outbox row was published more than `HELIX_REDISPATCH_AFTER` ago (default 15 min)
  and never claimed is republished; after 3 republishes it goes `dead` (`never_claimed`). Duplicate
  messages are harmless because only one claim per attempt is granted.

**Rollout with mixed versions** (gated by `HELIX_TASK_LEASES=off|claim|enforce`):

1. Apply both migrations (additive; old code ignores the columns and table). The orchestrator
   runs migrations at start (`cmd/orchestrator/main.go:58-61`).
2. Roll orchestrators in `claim` mode: outbox, relay, `ClaimTask`, renewals live; the sweeper does
   not reclaim and `CompleteTask` does not check attempts. Keep this rollout stage bounded:
   an orphaned claim waits for enforcement to recover it. Old replicas still publish inline and
   ignore the outbox. That is safe, only less durable.
3. Roll workers: claim before running, report in-flight refs. A new worker against an old
   orchestrator gets `UNIMPLEMENTED` from `ClaimTask` and runs as today; the old server drops the
   unknown heartbeat field 4.
4. Flip to `enforce` only when every worker claims. If enforce came earlier, old workers never
   claim, their tasks stay `ready`, and the sweeper would re-dispatch work they are running.
5. Rollback: set `off` first, and let the relay drain the unpublished outbox rows before
   downgrading, or tasks created by the new code with a failed inline publish are never sent.

Tests: an expired lease claimed before the sweeper returns `held`; after the sweeper advances
the attempt, a new worker can claim it and the former owner's late result is `superseded`.
Worker killed mid-task → lease expires → attempt 2 dispatched and completed, attempt 1's
late result superseded; `max_attempts` → `dead` + DLQ + run failed + jobs failed; claim on a
cancelled task → `superseded`; two sweepers, one reclaim; mixed mode (`claim`) never reclaims;
Python: claim `held`/`superseded`/`UNIMPLEMENTED` paths, heartbeat carries the in-flight set.

**As implemented (PR #48 review).** `docs/api.md` is the reference; these differ from the text above:

- `CompleteTask` and `Checkpoint` are fenced by attempt, and by owner on a claimed task, in every
  mode, `off` included. Step 2's "`CompleteTask` does not check attempts" let a `claim` replica
  accept a result that an `enforce` replica had already superseded. `CheckpointRequest` gained
  `optional string worker_id = 4` for the owner check.
- `claimed_by` is `UUID REFERENCES workers(id)` (immediate, no cascade) with a partial index, and
  `ClaimTask` locks the worker row `FOR KEY SHARE`. An unknown worker gets `FAILED_PRECONDITION`
  and registers again. S5.4a's worker pruning depends on this.
- Workers claim only with `HELIX_WORKER_TASK_LEASES=1` (step 3). A worker that always claimed
  could not start a task while the orchestrator was down, even in the default `off` mode.
- `HeartbeatResponse` field 2 stays free for S5.3's `cancel_tasks`.

## 3. S5.3 — cancellation reaches running workers (proto, needs S5.2c)

```proto
message HeartbeatResponse { bool drain = 1; repeated TaskRef cancel_tasks = 2; }
```

- On each heartbeat the server returns the refs from `in_flight_tasks` whose task or run is no
  longer live, so the worker hears about it within one heartbeat (~10 s). Queued tasks are covered by
  `ClaimTask` → `superseded`; nothing runs.
- The worker tracks every handler for each `(task_id, attempt_number)`, even if deliveries
  overlap with leases and Redis disabled. Cancellation stops I/O-bound work at its next await.
  When cancellation hits threaded training, signal a cooperative stop flag and wait for the
  training thread to exit while holding its slot. Shield the training future and its cleanup
  from cancellation so repeated signals cannot release the slot early. The callback around
  `model.fit` must check the stop flag using the pinned sentence-transformers version's hooks.
  Even if the callback cannot interrupt the current fit, keep the slot until the thread exits.
  A training error after the stop signal still yields cancellation. Each execution owns its
  checkpoint directory, upload key and candidate collection. Wait for the upload thread, then
  clean the directory before releasing the slot, reporting `status="cancelled"` (the store
  returns `superseded`) and acknowledging the message.
- Before `set_alias`, the worker re-checks any enabled lease, then sends a one-shot heartbeat
  naming the task and attempt, even with leases disabled or `ClaimTask` unavailable.
  A matching cancellation, or a heartbeat that still fails after the claim retry delays, aborts the
  swap. Cancellation can still race
  with the Qdrant swap after the final check because the two systems do not commit together (D6).
- An older orchestrator sends no `cancel_tasks` and still permits promotion after a successful
  heartbeat. Upgrade checkpoint readers before enabling the new fine-tune worker. Updated readers
  accept both legacy job-wide artifacts and the new execution-specific artifacts.

Tests: cancel during a slow fake handler stops it within two heartbeats and no `CompleteTask`
is accepted; cancel during "training" sets the stop flag and frees the training slot; cancel
before claim never starts the handler; cancel at "evaluating" before the gate leaves the
alias unchanged.

## 4. S5.4 — retention, stream limits, dead code

### S5.4a — data retention (ClickHouse schema + deletion policy)

Implemented. Postgres uses the existing schema and protects the latest outbox envelope for
live tasks so S5.2c can recover them even after a long outage. The isolated demo pack verifies
the production ClickHouse TTLs, then removes them before loading the pinned telemetry.

- ClickHouse: `migrations/clickhouse/202612240001_retention.sql` defines the 90-day TTL for
  `llm_calls` and `retrievals`. Collector startup adds it only when the table has no TTL and sets
  `materialize_ttl_after_modify = 0`. Operators catch up older parts one daily partition at a
  time using the [upgrade procedure](../infra/helm/README.md#s54a-retention-upgrade).
  The default of 90 days covers the miner's default 14-day window. `eval_events` has no TTL (D7).
- Postgres janitor (daily, one replica via `pg_try_advisory_lock`, batched `DELETE … LIMIT 1000`):
  `checkpoints` of terminal tasks older than 7 d; published `task_outbox` rows older than 7 d;
  `workers` with no heartbeat for 7 d and no claimed task. The janitor row-locks candidates,
  skips workers held by claims, and rechecks references before deletion. On the lease schema,
  worker pruning requires an immediate FK from `tasks.claimed_by` to `workers.id`.
  `runs`/`tasks` are kept (D7).
- MinIO: span payloads expire at 90 d when their key starts with `2` (dated keys start with the
  year) and their object tag is `helix-retention=span-payload`. The Compose and Helm jobs use the
  same script. `artifacts/` is outside this rule. Deleting
  archived or failed artifacts after N days is optional (D7).
- Rollout: see the upgrade procedure for ClickHouse catch-up and MinIO lifecycle updates. Tests
  cover Postgres lock contention, ClickHouse restart and partition catch-up, and expiration
  headers on the pinned MinIO image.

### S5.4b — `HELIX_TASKS` limits (event-bus config, not message shape)

Orchestrator startup creates the stream or updates it in place with `Retention=Limits`,
`Discard=Old`, `Duplicates=2m`, `Storage=File`, and `Replicas=1`. With
`HELIX_TASK_LEASES=enforce`, startup sets `MaxAge=7d` and `MaxBytes=$HELIX_TASKS_MAX_BYTES`
(default 1 GiB). In `off` (the default) and `claim`, startup clears both limits because
those modes cannot recover evicted deliveries. When replicas disagree on mode or cap, the
last successful startup determines the shared stream settings. Complete the S5.2c lease rollout
before enabling limits on an existing deployment.

The NATS 2.10 integration test checks all modes, stream identity, retention of acked and pending
messages, durable ACK position, eviction at capacity, and retention after switching back to
`off`. The Postgres and NATS recovery test ages out live deliveries on a dedicated disposable
broker (`HELIX_TEST_NATS_EXPIRY_URL`) and verifies lease and outbox recovery.
See the [stream upgrade procedure](../infra/helm/README.md#s54b-task-stream-upgrade).

### S5.4c — remove `SubscribeCompletions` (no sign-off needed)

Implemented before S5.4b. The subscriber and subject constants were removed. Workers report
results through gRPC `CompleteTask`.

## 5. Smaller deferred items: mostly already on disk

| Item | State on master | Remaining work | Sign-off? |
|---|---|---|---|
| Intermediate `mining/training/evaluating` | Shipped: `__main__.py:291`, `:326`, `:346` → `remote_engine.py:62-82` → `server.go:233-247` → `embedding.go:249-282` | (i) The phase string is not validated, so a checkpoint `{"phase":"promoted"}` would set a terminal status (`embedding.go:267-274`): whitelist the three phases, forward-only. (ii) `finetune_jobs.status` stays `pending` until finalized, although the column lists phases (`202606160001_finetune_jobs.up.sql:7`): mirror `mining`/`training`/`promoting` in the same transaction. | (i) no; (ii) yes, light: new values appear in REST `finetune_jobs.status` |
| Presigned `artifact_uri` | Shipped: `handler.go:994`, `:1003-1019`, `:1040`; scope `internal/minio/presigner.go:24`, `:69` | None. Artifact cleanup is S5.4a | no |
| Real `TrainConfig` in `embedding_jobs.config` | Shipped on the trained path: `__main__.py:389` → **PR26** `finalize.go:106-108`, `:329` | Jobs that end before training, fail or are cancelled keep `'{}'` (`finetune.go:414`), and PR26 overwrites config with `'{}'` when the output has none. Send `config` in the `training` checkpoint and write it in `UpdateEmbeddingJobPhase`; finalize overwrites only when the output carries one. | no (checkpoint state is opaque JSON; no schema/proto) |

## 6. Decisions for the maintainer

| # | Decision | Recommendation |
|---|---|---|
| D1 | Lease granularity: per task (renewed by heartbeat) or per worker (`docs/api.md:37`) | Per task: it also catches a live worker that lost a task |
| D2 | Recover projections by re-deriving from `tasks` (S5.2a) or by an outbox row written in `CompleteTask` | Re-derive: no hot-path write, no schema |
| D3 | `POST` returns 201 when only the inline publish fails, plus an optional `Idempotency-Key` | Yes to both (public API change, documented in `docs/api.md`) |
| D4 | `max_attempts` per workflow | `deep_research` 3; `finetune_job` 1: a retry repeats a multi-hour fit and a second canary run on the same split |
| D5 | Unclaimed `ready` policy | Republish after 15 min, `dead` after 3 republishes |
| D6 | Cancel vs alias swap | Accept the window after the pre-swap heartbeat response until Qdrant commits the swap |
| D7 | Retention | 90 d for `llm_calls`/`retrievals`/span blobs; keep `eval_events`, `runs`, `tasks`, promoted artifacts; 7 d for checkpoints, outbox, dead workers |
| D8 | Stream retention: Limits + MaxAge/MaxBytes, or WorkQueue | Limits with an in-place update. NATS 2.10 rejects switching to WorkQueue on an existing stream. |
| D9 | Ship order | S5.4c, S5.2a → S5.2b → S5.2c → S5.3 → S5.4b; S5.4a and §5 any time |

Docs to update per slice: `docs/api.md`, `docs/data-model.md`, `docs/architecture.md:93`, `:209`
(they describe redelivery and checkpoint resume that do not exist yet), `CHANGELOG.md`, `ISSUES.md`.
