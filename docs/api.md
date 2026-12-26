# API Surfaces

Helix exposes four surfaces. Each is small on purpose; the platform is opinionated about what belongs at the edge versus inside the workflow.

| Surface | Audience | Transport | Stability |
|---|---|---|---|
| gRPC | Workers ↔ control plane | gRPC, shared bearer token, optional TLS | Internal. Breaking changes allowed with proto version bump. |
| REST + SSE | Dashboard, external tooling | HTTPS, JSON, ISO-8601 UTC | Public. Semver under `/api/v1/`. |
| Python SDK | Workflow authors | In-process + REST/gRPC underneath | Public. Semver. |
| CLI | Operators, demos | Wraps REST | Public. Semver. |

All public surfaces use a single error envelope:

```json
{ "error": { "code": "RUN_NOT_FOUND", "message": "no run with id=run_01H...", "details": {} } }
```

Codes are stable enums documented per endpoint. Lists are cursor-paginated with `?cursor=` and `?limit=` (max 200). Timestamps are RFC 3339 UTC. IDs are ULIDs prefixed by entity (`run_`, `task_`, `wf_`, `ds_`, `eval_`, `emb_`).

## gRPC (workers ↔ control plane)

Defined in `proto/helix/v1/`. Generated Python stubs live under `worker/helix/v1/`.

**Authentication and transport.** Every call, unary and streaming, carries `authorization: Bearer <token>` metadata, where the token is `HELIX_GRPC_TOKEN` set to the same value on the orchestrator and the workers. A missing or wrong token returns `Unauthenticated`. Server TLS is optional: set `HELIX_GRPC_TLS_CERT_FILE` and `HELIX_GRPC_TLS_KEY_FILE` on the orchestrator (both or neither), and give workers a `grpcs://` orchestrator URL, plus `HELIX_GRPC_TLS_CA_FILE` (`--grpc-tls-ca-file`) when the certificate is not signed by a system root. Without TLS the token travels in plaintext, and the orchestrator logs a warning on a non-loopback bind.

Running without a token is a loopback-only dev mode. The orchestrator refuses to start when `HELIX_GRPC_TOKEN` is empty and `BIND_ADDR` is not a loopback address, and a worker refuses to connect to a non-loopback orchestrator without one. A worker also rejects `HELIX_GRPC_TLS_CA_FILE` with a URL that is not `grpcs://`.

**Limits.** The orchestrator rejects messages over `HELIX_GRPC_MAX_RECV_MSG_BYTES` (default 4194304, 4 MiB) with `ResourceExhausted`. `CompleteTask` accepts the statuses `succeeded`, `failed`, and `cancelled`: `cancelled` is superseded when the task, run, or attempt is no longer live and returns `InvalidArgument` without writing when the task's current attempt is still live; any other status returns `InvalidArgument` and writes nothing.

**`CompleteTask` errors** say whether repeating the call can succeed. `NotFound`: unknown or malformed task id. `InvalidArgument`: Postgres cannot store these values (SQLSTATE class 22, e.g. `\u0000` in `output_json`). `Unavailable`: any other store error, including the database being down; retry with backoff.

mTLS with per-worker certificates remains the target; it is not implemented.

### Orchestrator service

```proto
service Orchestrator {
  rpc RegisterWorker(RegisterWorkerRequest) returns (RegisterWorkerResponse);
  rpc Heartbeat(stream HeartbeatRequest) returns (stream HeartbeatResponse);
  rpc CompleteTask(CompleteTaskRequest) returns (CompleteTaskResponse);
  rpc Checkpoint(CheckpointRequest) returns (CheckpointResponse);
  rpc ClaimTask(ClaimTaskRequest) returns (ClaimTaskResponse);
}
```

- **RegisterWorker** returns a worker UUID and the lease duration in seconds.
- **ClaimTask** takes the task UUID, dispatch attempt number, and worker UUID. `granted`
  starts a 30-second lease for a ready task or extends the same owner's live lease.
  `held` asks the worker to delay redelivery while the attempt is held, including after
  expiry while it awaits the sweeper. `superseded` asks the worker to ack and skip an
  unknown task, mismatched attempt, or terminal task or run. `FAILED_PRECONDITION` means
  the worker UUID has no `workers` row, for example after worker pruning: the worker
  registers again and claims with its new UUID. The claim locks the worker row, and
  `tasks.claimed_by` references `workers(id)`, so the owner of a claim cannot be deleted.
- **Heartbeat** is bidirectional. Every 10 seconds the worker reports load and the
  `(task_id, attempt_number)` pairs it is executing or still reporting. The server answers
  each request with a drain flag and `cancel_tasks` (any refs from `in_flight_tasks` whose
  task or run is no longer live, or whose attempt was superseded), and renews that worker's
  matching, unexpired leases for 30 seconds. It ends the stream with `FAILED_PRECONDITION` for
  an unregistered worker, which then registers again. A worker replaces a stream that has not
  answered 10 seconds after a response was due. On `cancel_tasks`, the worker cancels matching
  in-flight handlers, signals threaded training to stop cooperatively while holding its slot
  until the thread exits, cleans its checkpoint directory, and reports `status = "cancelled"`.
- **CompleteTask** records a result and returns `accepted` or `superseded`. Terminal tasks
  and runs always supersede late results. In every lease mode a result is also superseded
  when its attempt number differs from the task's current attempt, or when the task is
  claimed and the result's `worker_id` is not the owner. An unclaimed task accepts a result
  for its current attempt from any worker. Superseded results leave state unchanged. A
  `cancelled` status returns `superseded` when the task, run, or attempt is non-live and
  returns `InvalidArgument` on a live current attempt.
- **Checkpoint** persists progress for a long-running task in Postgres. Field 4, `worker_id`,
  names the sender. A checkpoint that `CompleteTask` would supersede is acknowledged and
  ignored, so a stale attempt cannot replace the current checkpoint or advance the linked
  jobs. Workers send JetStream `in_progress` separately to extend the broker's visibility
  timeout.

#### Task lease rollout

Set `HELIX_TASK_LEASES` on the orchestrator and `HELIX_WORKER_TASK_LEASES=1` on the workers.
Both default to off. A worker with the setting off never calls `ClaimTask`, so an orchestrator
outage delays its reports and cannot keep a task from running. The startup migration adds
the lease columns and applies to all three orchestrator modes. Every mode fences `CompleteTask`
and `Checkpoint` by attempt and owner. The mode controls only `ClaimTask`, renewals and the sweep.

1. Roll all orchestrators to this release in `claim`, and wait until no replica of an earlier
   release is left. An earlier release accepts a result for any attempt, so it must never run
   beside a replica that sweeps. Claims and renewals are live. Keep this phase brief: an
   expired claim waits for enforcement, and a claimed task accepts only its owner's result.
2. Roll workers with `HELIX_WORKER_TASK_LEASES=1`. A worker that receives `UNIMPLEMENTED` from
   an old orchestrator or from `off` mode uses legacy delivery. It retries a claim that failed
   with an outage code up to five times, with about 8 seconds of backoff in total, under the
   same worker UUID. That renews a claim whose response was lost. Then it leaves the delivery
   to the broker. A claiming worker therefore starts no task while the orchestrator is
   unreachable. Old orchestrators ignore
   heartbeat field 4 and checkpoint field 4.
3. After all workers claim and any legacy work in progress has drained, roll orchestrators
   to `enforce`, which adds the sweep. `claim` and `enforce` replicas of this release can run
   side by side during the roll, because both fence.
4. Before leaving `enforce`, for a rollback or a return to `claim` or `off`, stop new
   submissions and wait until no task is `ready` or `running`. Leaving `enforce` stops the
   sweeper, and a `ready` task whose message the stream already evicted has no other way back:
   it has no unpublished outbox row and nobody has claimed it. Restoring `enforce` recovers it.
   Then drain active claimed work, turn the worker setting off, set `off` and let
   the relay drain unpublished outbox rows before downgrading. `off` is the default and leaves
   the outbox relay enabled. It still fences: a task left claimed accepts only its owner's
   result and stays `running` until an `enforce` replica sweeps it.

In `enforce`, the sweeper checks every 10 seconds. After an expired lease, it queues the next
attempt from the beginning. `deep_research` and other workflow pools have three executions,
and `finetune_job` has one. A published delivery that remains ready for
`HELIX_REDISPATCH_AFTER` (a positive duration, default `15m`) is republished with a new
dispatch number. The sweep allows three such republishes after the initial dispatch or
the most recent execution retry. Unclaimed deliveries consume only the redispatch budget.
A task that exhausts either budget becomes `dead`, the run becomes `failed`, and the
dead-letter row records `lease_expired` or `never_claimed`. The projection reconciler
then fails any linked finetune and embedding jobs still in flight.

#### Task stream limits

`HELIX_TASKS` uses Limits retention, oldest-first eviction, file storage, one replica, and a
two-minute publish deduplication window. With `HELIX_TASK_LEASES=enforce`, orchestrator startup
sets a seven-day maximum age and a 1 GiB default byte cap. Set `HELIX_TASKS_MAX_BYTES` to a
positive integer in bytes to change the cap. In `off` (the default) and `claim`, startup removes
both limits because recovery of evicted dispatches requires enforcement. Keep the mode and cap
consistent across replicas. The last successful startup determines the shared stream settings.

Either limit can remove an undelivered or unacknowledged message. JetStream can acknowledge a
publish and immediately evict the message if it alone exceeds the cap. Size the cap
above the largest stored dispatch, including NATS headers and storage overhead. In enforce
mode, the recovery rules above apply even after the broker has removed the original message.
The stream does not distinguish retries from new work, so while the backlog exceeds the
cap, a republished dispatch can evict another one, including an earlier retry. The sweeper
handles at most 100 tasks of each kind every 10 seconds, and a task that keeps losing this race
ends as `never_claimed`. A running task can still renew its lease and complete through gRPC. A ready task needs an
outbox row for automatic redispatch. [Upgrade procedure](../infra/helm/README.md#s54b-task-stream-upgrade)

### EvalRunner service

```proto
service EvalRunner {
  rpc SubmitEval(SubmitEvalRequest) returns (SubmitEvalResponse);
  rpc PublishExampleResult(PublishExampleResultRequest) returns (PublishExampleResultResponse);
}
```

`PublishExampleResult` writes one row per example per scorer to ClickHouse `eval_events` synchronously. This is the only synchronous ClickHouse write path. Eval workers batch results in groups of 50.

### Embeddings service

```proto
service Embeddings {
  rpc StartFineTuneJob(StartFineTuneJobRequest) returns (StartFineTuneJobResponse);
  rpc PromoteModel(PromoteModelRequest) returns (PromoteModelResponse);
}
```

`PromoteModel` flips the `corpus.active` Qdrant alias from the current collection to a candidate collection. Atomic on Qdrant's side. Records the promotion in `embedding_jobs` with the previous collection name for one-call rollback.

### Proto conventions

- One service per `.proto` file.
- Field numbers never reused. Reserved numbers documented in the proto.
- `optional` for nullable scalars. Empty repeated fields are unset, not absent.
- Breaking changes go to `proto/helix/v2/` rather than mutating v1. Both versions can run in parallel during transitions.

## REST + SSE (`/api/v1/`)

JSON over HTTPS. Authenticated via bearer token in `Authorization: Bearer <token>` for v1. SSE endpoints use the same auth header.

`GET /healthz` (outside `/api/v1/`) is unauthenticated and is the liveness probe: `200 {"status":"ok"}`, or `503 {"status":"unavailable"}` only when the NATS connection is permanently closed (a restart fixes that; the client otherwise reconnects forever).

`GET /readyz` (outside `/api/v1/`) is unauthenticated and is the readiness probe: `200 {"status":"ok"}` when Postgres answers a ping within 2s, otherwise `503 {"status":"unavailable"}`. NATS is not checked, because the same Service carries gRPC `CompleteTask`/`Checkpoint`, which need only Postgres; a NATS disconnect is logged. Failure reasons are logged, never returned.

Request bodies are capped at 1 MiB; a larger body gets `413 {"error":"request body too large"}`. The bearer token is compared in constant time.

### Runs

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/runs` | Submit a run. Body: `{workflow_name, input?, submitted_by?}` |
| GET | `/api/v1/runs/{run_id}` | Fetch run state including task tree |
| GET | `/api/v1/runs` | List runs, filterable by `workflow_id`, `status`, `created_after` |
| POST | `/api/v1/runs/{run_id}/cancel` | Cancel a run that has not finished. Repeating it on a cancelled run is a no-op. See "Cancelling a run". |
| GET | `/api/v1/runs/{run_id}/events` | SSE stream of lifecycle events (`task.started`, `task.completed`, `task.failed`, `run.completed`, `run.failed`, `checkpoint.created`) |
| POST | `/api/v1/runs/{run_id}/replay` | Create a new run that replays this one. Body: `{mode: "deterministic"|"live", overrides?}` |

#### Submitting runs and finetune jobs

`POST /api/v1/runs` and `POST /api/v1/finetune-jobs` return `201 Created` once the resource and
its task dispatch are committed to Postgres. The orchestrator tries to publish inline and retries
pending dispatches in the background. A failed inline publish still returns `201`.
JetStream deduplicates attempts to publish the same task within its duplicate window, which
defaults to two minutes.

`POST /api/v1/runs` uses `workflow_name` as the dispatch pool. It returns `400 Bad Request`
when the name is empty or contains a dot, whitespace, a wildcard (`*` or `>`), or a control
character. Finetune jobs use the fixed dispatch pool `finetune_job`.

Send an optional `Idempotency-Key` header to safely retry a submission after a lost response.
A repeat on the same endpoint returns `200 OK` with the current representation of the original
run or job. The first successful submission wins even if a later valid body differs. A repeat
creates no rows and uses no additional finetune canary slot. Keys are case-sensitive, scoped to
`submitted_by`, and retained with the run. The run endpoint uses the optional body field
(`""` when omitted). The finetune endpoint uses the fixed submitter `api`.

Both endpoints share the key namespace. If that submitter already used the key on the other
endpoint, the response is `409 Conflict`. Both endpoints return `400 Bad Request` for multiple
key values or a key that exceeds 255 bytes, is invalid UTF-8, or contains a NUL character.
`POST /api/v1/runs` also returns `400 Bad Request` when a nonempty key accompanies a
`submitted_by` longer than 512 bytes. An empty or omitted key makes each valid request a new
submission without that submitter limit.

During a rolling upgrade, enable keyed clients once all orchestrators support the header.
Older replicas ignore it. The migration queues new submissions only. Before rolling back the
orchestrators, drain unpublished outbox rows so pending tasks can reach JetStream.

> **Implemented (M1–M5):** `POST`/`GET`/list/cancel/trace on `/api/v1/runs`. As of M4,
> `GET /api/v1/runs/{run_id}` returns run fields plus a `tasks` array. As of M5,
> `GET /api/v1/runs/{run_id}/trace` returns `{trace_id, spans:[...]}` from ClickHouse;
> blob attributes are rewritten to presigned HTTPS GET URLs (1h expiry) only when the key
> ends in `_uri` and the value is `s3://<S3_BUCKET_BLOBS>/` with a key under `YYYY/MM/DD/`
> or `artifacts/`; any other value, `s3://` or not, is returned as text. Returns
> 503 when `CLICKHOUSE_URL` is not set. `web/openapi.yaml` (now includes `SpanRecord` +
> `TraceResponse`) is the source for dashboard-generated types. SSE and `replay` not yet.

#### Cancelling a run

`POST /api/v1/runs/{run_id}/cancel` has no body. In one transaction it cancels the run, its
pending, ready and running tasks, and the finetune and embedding jobs linked to it. Tasks that
already succeeded, failed or died keep their status and attempt history.

| Status | Body | When |
|---|---|---|
| `200` | `{"status":"cancelled","run_id":"..."}` | The run was pending or running, or was already cancelled. A repeat is identical to the first call and changes nothing. |
| `404` | `{"error":"run not found"}` | No such run (an ID that is not a UUID counts as unknown). |
| `409` | `{"error":"run already finished"}` | The run already `succeeded` or `failed`. Nothing is changed. |
| `500` | `{"error":"failed to cancel run"}` | Anything unexpected. Normally the transaction rolled back and nothing changed, but if the connection is lost while the outcome is being committed, the cancel may or may not have taken effect: refetch the run, or repeat the request (cancel is idempotent). |

A cancelled finetune job gets `finetune_jobs.status = 'cancelled'`. Its embedding job, if it was
still in flight (`queued`, `mining`, `training`, `evaluating`), becomes `failed` with
`metrics.reason = "cancelled"`; metrics already recorded stay. Jobs already in a terminal status
are left alone. Queued tasks are dropped at `ClaimTask` (`superseded`). Running workers hear about
the cancellation on their next heartbeat (~10 s) via `cancel_tasks`, cancel in-flight I/O or
cooperatively stop threaded training while holding its slot until the thread exits, clean up the
checkpoint directory, and report `status = "cancelled"` (`CompleteTask` returns `superseded`).
Before `set_alias` swaps `corpus.active`, a claiming worker also re-checks `ClaimTask` and aborts
the swap if `superseded` or `held` (leaving only the millisecond window between that check and the
swap). A result or checkpoint the worker sends after cancellation is superseded or ignored: the
`Checkpoint` RPC still returns an empty response, and the stored checkpoint and both job
projections stay as they were at cancellation.

When a worker reports a finetune task result and `CompleteTask` accepts it, the orchestrator then
writes the finetune job and its embedding job in one short transaction. Both are found through the
stored linkage (the task's run, `finetune_jobs.run_id`, `embedding_jobs.finetune_job_id`), never
through `job_id` in the output.

| Worker result (task `succeeded`) | `finetune_jobs.status` / `outcome` | `embedding_jobs.status` |
|---|---|---|
| `outcome: "promoted"` | `promoted` / `promoted` | `promoted` (`promoted_at` set) |
| `outcome: "archived"` | `archived` / `archived` | `archived` |
| `outcome: "no_failures"` | `no_failures` / `no_failures` | `archived` |
| `outcome: "no_triplets"` | `no_triplets` / `no_triplets` | `archived` |
| any other result (below) | `failed` / the raw outcome if it could be read, else null | `failed` |

For a valid outcome, `embedding_jobs.metrics` holds the worker's metrics (arm means, gate, paired,
deltas, the worker's own `reason`) plus `outcome`, the raw outcome. An accepted `succeeded` result
that is not a usable outcome is never left pending: both jobs become `failed`, no new status is
used, and `embedding_jobs.metrics.reason` carries a store-owned code (the finetune job's `error`
is `incomplete result: <code>`):

- `missing_output`: no output (no bytes, or JSON `null`).
- `malformed_output`: valid JSON that is not an object, or a field of the wrong type, or a count
  the database cannot hold: `failures` and `triplets` must be integers from 0 to 2147483647 (a
  Postgres `INTEGER`). Omitted or null counts default to zero. Counts such as `2147483648`, `-1`, `1.5` and `1e3` are malformed; `before_recall` and
  `after_recall` must be numbers when present, and an explicit `null` is malformed. Worker numbers are then not trusted and are left null; a
  readable `outcome` is still kept.
- `missing_outcome`: an object whose `outcome` is absent, null or empty.
- `unsupported_outcome`: any outcome other than the four above, including `done` and `failed`.

The outcome is read once, from the exact lower-case `outcome` key, and that one value sets the
status, the raw `outcome`, `metrics.outcome` and the promotion flag. Keys that differ only by case
(`Outcome`, `Triplets`) are ignored, so `{"outcome":"archived","Outcome":"promoted"}` is
`archived`. The worker's `gate`, `paired` and `deltas` values are stored as opaque Postgres
`jsonb`. A result with no allowed training config fields preserves `embedding_jobs.config`,
which starts as `{}`.

What can reach the finalizer: `tasks.output` is JSONB, so invalid JSON (and whitespace-only
bytes) makes `CompleteTask` fail before it accepts anything. The worker gets an error, nothing is
written, and the jobs stay in flight; it can retry with valid output. Only a missing output (no
bytes, which stores a null output) and values representable as Postgres `jsonb` are accepted.
Inline finalization and periodic recovery both validate the stored JSONB representation, including
any normalization PostgreSQL applied to number spellings and duplicate keys.

For an incomplete result whose object is still well-typed (`missing_outcome`,
`unsupported_outcome`), its metrics, counts, config and artifact are still recorded, and a `reason`
the worker sent moves to `metrics.worker_reason`. A valid result keeps the worker's reason in
`metrics.reason`. A task reported `failed` fails both jobs
without reading the output. Every `failed` embedding job from these paths records
`metrics.reached_evaluating`, true when its stored status before the write was `evaluating`.
A phase checkpoint stores the raw task state and updates both linked jobs in the same
transaction. The accepted phases `mining`, `training`, and `evaluating` appear under those names
on the embedding job and as `mining`, `training`, and `promoting` on the finetune job returned by
`GET /api/v1/finetune-jobs` and `GET /api/v1/finetune-jobs/{job_id}`. Statuses advance only.
A delayed training checkpoint can fill an empty config while both jobs are active. If the
checkpoint commits before cancellation, the cancelled job retains the config.

The embedding job list and detail return the stock worker's training hyperparameters in
`config`. Checkpoints, final results, and reads of legacy rows apply the same allowlist.

| Fields | Accepted values |
|---|---|
| `lr`, `warmup_ratio` | JSON numbers |
| `batch_size`, `epochs`, `negatives_per_query`, `seed` | JSON integers |
| `loss` | `"info_nce"` |

A checkpoint or completion config can contain a subset of these fields. Unknown fields and
values of the wrong type are omitted.

Reads also return two labels on seeded rows: `synthetic` (boolean) and `provenance`
(`authored`, `authored-state` or `offline-replay`). Checkpoints and results cannot write them.

A superseded completion, a cancelled job and a job already finalized are left unchanged. If the
write after the completion's commit fails, the task is complete and the jobs stay in flight.
The orchestrator retries from committed task state every 30 seconds once the run has been
finished for a minute. Recovery treats a `dead` task as failed.

Failure and rollout notes:

- **Mixed-version worker cancellation.** Workers on releases before S5.3 ignore
  `HeartbeatResponse.cancel_tasks` and keep running until `CompleteTask` returns `superseded`;
  orchestrators before S5.3 never send `cancel_tasks`. Workers without `HELIX_WORKER_TASK_LEASES=1`
  or against an `off`-mode orchestrator do not call `ClaimTask` before running or before
  `set_alias`.
- **Runs cancelled before this change are not reconciled.** The old cancel marked only the run and
  its tasks, so a legacy cancelled run can still have a live finetune job or an in-flight embedding
  job. Repeating the cancel on it returns `200` and, by design, changes nothing; this slice makes no
  retrospective data update. A read-only query to list them is in `ISSUES.md` ("Before deploying
  S1.4").
- **Rollout:** drain the old orchestrator's HTTP and gRPC writers before the new ones take
  traffic. The old `CompleteTask` locked the task before the run, the reverse of the new order, so
  both versions writing at once can deadlock (Postgres aborts one transaction) and the old version
  ignores every terminal-state guard above. **Rollback** to the old version restores the old write
  behaviour, including the guards' absence; rows the new version wrote use existing statuses
  (`cancelled` finetune job, `failed` embedding job with `metrics.reason = "cancelled"`), so no data
  change is needed either way. No schema change is involved.

By-ID reads (`GET /runs/{run_id}`, `/runs/{run_id}/trace`, `/finetune-jobs/{job_id}`,
`/embedding-jobs/{job_id}`) return `404` only when the row does not exist, and a generic `500`
when the lookup itself failed. They keep returning `503` when the backing service is not configured.

Replay modes:
- `deterministic` short-circuits every recorded LLM call, retrieval, and tool call by `(input_hash, model_id, tool_name)`. Used for debugging and regression. Bytewise-identical output is the contract.
- `live` re-executes against current models and indices. Used for comparison runs after a model promotion or prompt change.

### Workflows

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/workflows` | List registered workflows |
| GET | `/api/v1/workflows/{workflow_id}` | Get workflow definition |
| GET | `/api/v1/workflows/{workflow_id}/runs` | Recent runs for this workflow |

Workflows are registered at worker startup by importing the module containing `@helix.workflow` decorators. There is no REST endpoint to create workflows; that path goes through code.

### Traces

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/runs/{run_id}/trace` | Full trace for a run in OTel JSON format. Large blobs (prompts, completions, retrieval payloads) are returned as signed MinIO URLs. |
| GET | `/api/v1/spans/{span_id}` | Single span detail, with blobs inlined when under 64KB. |

The dashboard hydrates blobs lazily on click.
Run records remain available after their spans, LLM calls and retrievals expire at 90 days.
Tagged offloaded payloads also expire 90 days after upload. [Data retention](data-model.md#data-retention)

### Datasets

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/datasets` | List datasets |
| GET | `/api/v1/datasets/{dataset_id}` | Dataset metadata + content_hash + row count |
| POST | `/api/v1/datasets` | Create dataset. Multipart upload of JSONL. Server computes SHA-256 and rejects on collision with a different name. |
| GET | `/api/v1/datasets/{dataset_id}/rows` | Paginated row access for the dashboard preview |

Datasets are immutable. New versions are new datasets, conventionally named `name@v2`, `name@v3`.

### Evals

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/evals` | Submit an eval. Body: `{workflow_id, dataset_id, scorers, concurrency}` |
| GET | `/api/v1/evals/{eval_id}` | Eval status + aggregate metrics |
| GET | `/api/v1/evals/{eval_id}/results` | Per-example results, paginated |
| GET | `/api/v1/evals/{eval_id}/compare?baseline={eval_id}` | Diff against a baseline eval: per-example deltas and bootstrap CIs on each metric |

### Retrievals

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/retrievals` | Search retrievals across runs. Filters: `run_id`, `query_contains`, `recall_at_10__lt`, `failure_signature`, `created_after` |
| GET | `/api/v1/retrievals/{retrieval_id}` | One retrieval with query, top-k, scores, labels |
| POST | `/api/v1/retrievals/mine` | Trigger an ad-hoc failure mine over a time window. Body: `{since, until, signatures}` |

### Embeddings

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/embeddings/jobs` | List fine-tune jobs |
| GET | `/api/v1/embeddings/jobs/{job_id}` | Job status, training curves, eval deltas |
| POST | `/api/v1/embeddings/jobs` | Start a fine-tune job. Body: `{base_model, training_set_id, eval_set_id, hyperparams}` |
| POST | `/api/v1/embeddings/jobs/{job_id}/promote` | Flip `corpus.active` alias to this job's collection. Records previous for rollback. |
| POST | `/api/v1/embeddings/rollback` | Flip alias back to the previous active collection. |

### Workers

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/workers` | List workers with pool, status, current load |
| POST | `/api/v1/workers/{worker_id}/drain` | Mark a worker for drain. It finishes in-flight tasks and stops accepting new ones. |

## Metrics (Prometheus)

The orchestrator and collector each serve `GET /metrics` on their own listener, separate from the
REST and gRPC ports. It is **unauthenticated**, so it binds loopback by default and logs a warning
when bound elsewhere. A listener that cannot start is logged and the process keeps running.

| Env var `HELIX_METRICS_ADDR` | Orchestrator | Collector |
|---|---|---|
| unset or empty | `127.0.0.1:9464` | `127.0.0.1:9465` |
| `off` | disabled | disabled |

Scraping from another pod needs it set explicitly, e.g. `0.0.0.0:9464` (orchestrator) or
`0.0.0.0:9465` (collector), with access restricted by the network.

Both export the Go runtime and process metrics. No metric is labelled with a task ID, run ID or
user-supplied string.

| Process | Metric | Labels |
|---|---|---|
| orchestrator | `helix_dispatch_publish_total` | `result` = `ok`, `error` |
| orchestrator | `helix_dispatch_publish_duration_seconds` (histogram) | |
| orchestrator | `helix_task_completions_total` | `status` = `succeeded`, `failed`, `other`; `disposition` = `accepted`, `superseded`, `error` |
| orchestrator | `helix_tasks_stream_messages` (retained in `HELIX_TASKS`, acked ones included; not the backlog) | |
| orchestrator | `helix_tasks_consumer_pending`, `_ack_pending`, `_redelivered` | `consumer` |
| orchestrator | `helix_tasks_queue_scrape_ok` (0 when NATS cannot be read; queue gauges are then absent) | |
| collector | `helix_collector_rows_written_total`, `_rows_dropped_total` (buffer full), `_flush_errors_total` | `table` = `spans`, `retrievals`, `llm_calls` |
| collector | `helix_collector_buffer_depth` | `table` |

"Written" means sent to ClickHouse, which inserts asynchronously. Rows lost to a failed flush show
up in `flush_errors_total` (per batch), not in `rows_dropped_total`.

## Python SDK

The SDK is the primary authoring surface. Workflow code is plain Python; decorators register it with the runtime.

### Defining a workflow

```python
import helix

@helix.task(retries=3, timeout="30s")
async def decompose(query: str) -> list[str]:
    ...

@helix.task(retries=2, timeout="2m")
async def retrieve(subquery: str) -> list[helix.Doc]:
    ...

@helix.task(retries=1, timeout="3m")
async def synthesize(query: str, evidence: list[helix.Doc]) -> helix.Answer:
    ...

@helix.workflow(name="deep_research", version="1.0.0")
async def deep_research(query: str) -> helix.Answer:
    subqueries = await decompose(query)
    evidence = await helix.gather(*(retrieve(sq) for sq in subqueries))
    flat = [doc for sublist in evidence for doc in sublist]
    return await synthesize(query, flat)
```

Decorator metadata is the DAG. `helix.gather` is the parallel construct; control flow (if/else, loops) materializes as dynamic edges at runtime. There is no separate graph language.

### Submitting a run

```python
client = helix.Client(endpoint="https://helix.example.com", token=os.environ["HELIX_TOKEN"])

run = client.submit("deep_research", input={"query": "..."})
result = run.wait(timeout=300)

# Or stream events
for event in run.stream():
    print(event.type, event.data)
```

`client.submit` accepts `idempotency_key` to dedupe across crashes.

### Eval harness

```python
from helix.eval import evaluate, scorers

result = evaluate(
    workflow="deep_research",
    dataset="hotpotqa_distractor_dev@v1",
    scorers=[scorers.answer_f1, scorers.citation_precision, scorers.retrieval_recall_at_k(k=10)],
    concurrency=8,
)

print(result.metrics)        # aggregate
print(result.per_example)    # rows
```

Custom scorers:

```python
@helix.scorer(name="my_metric")
def my_metric(example, prediction) -> float:
    ...
```

Scorers receive the example dict and the workflow's output. They return either a float or a `helix.eval.ScoreResult` with subscores.

### Local execution

For development, workflows run in-process without the runtime:

```python
result = await deep_research.local(query="...")
```

This path skips Postgres, NATS, and ClickHouse. Useful for unit tests. Behavior diverges from the runtime only in retry semantics (none) and telemetry (none).

## CLI

A single `helix` binary, distributed via `pip install helix-cli` and a GitHub release tarball. Config at `~/.helix/config.yaml`:

```yaml
endpoint: https://helix.example.com
token: hex_...
default_workflow: deep_research
```

Top-level verbs:

```
helix run submit <workflow> --input '{"query":"..."}'
helix run get <run_id>
helix run replay <run_id> [--live]
helix run cancel <run_id>

helix workflow list
helix workflow show <workflow_id>

helix eval submit --workflow <name> --dataset <id> --scorers answer_f1,citation_precision
helix eval get <eval_id>
helix eval compare <eval_id> --baseline <eval_id>

helix dataset list
helix dataset push <path/to/data.jsonl> --name <name>

helix mine --since 7d --signatures lexical_only,semantic_mismatch

helix embed train --base nomic-embed-text-v1.5 --training-set <id> --eval-set <id>
helix embed promote <job_id>
helix embed rollback

helix worker list
helix worker drain <worker_id>
```

All commands accept `--json` for machine-readable output and `--endpoint` / `--token` to override config.

## Authentication

**v1:**
- REST: bearer token in `Authorization` header. Tokens are issued via `helix-admin token create` (a separate binary that talks to Postgres directly). Tokens are opaque, scoped to the cluster, and have a `created_by`, `name`, and `expires_at`.
- gRPC: one shared bearer token (`HELIX_GRPC_TOKEN`) in `authorization` metadata, with optional server TLS; see [gRPC](#grpc-workers--control-plane). Target/future: mTLS, with worker certs issued at provisioning time by a private CA whose root is bundled with the orchestrator.
- SSE: same bearer token as REST, passed in the `Authorization` header.

**v2 (post-launch):**
- OIDC / OAuth2 with per-user tokens.
- Token scopes (`runs:read`, `runs:write`, `embeddings:promote`, etc.).
- Optional audit log of mutating REST calls.

The v1 model is intentionally minimal. Helix runs single-tenant per deployment, and the dashboard sits behind a reverse proxy that handles user-facing auth.
