## Unreleased

- Fixed embedding fine-tuning silently dropping hard negatives when triplets have different counts.

- Documented the BRIGHT economics random-control experiment and archived its
  paired recall scores, protocol, scripts, and verification records.

- Documented the full-corpus BRIGHT biology experiment, its paired recall@10
  results, and the local reproduction procedure.

- In lease enforcement mode, bounded the `HELIX_TASKS` JetStream stream to seven days and 1 GiB by default (S5.4b). Orchestrator startup reconciles the stream in place and preserves durable consumers. In `off` and `claim`, startup clears both limits so dispatches stay available without outbox recovery. The last successful startup sets the limits when replicas disagree on mode or cap. The orchestrator binds its listeners and opens its stores before it configures the stream, so a replica that cannot start does not apply limits.
- Propagated run and task cancellations to every matching in-flight worker handler through `HeartbeatResponse.cancel_tasks` (S5.3). Before swapping `corpus.active`, workers recheck any enabled lease and send a final heartbeat in every lease mode. Each fine-tune execution has its own checkpoint directory, artifact and candidate collection. Cancellation wins over a training error after the stop signal, and the worker waits for training and upload threads and removes the checkpoint before releasing its slot. Serving can load both legacy and execution-specific checkpoints.
- Added `migrations/202612260001_retention_indexes.up.sql` with supporting indexes for the Postgres retention janitor (`checkpoints_updated_at_idx` on `checkpoints (updated_at, task_id)` and partial index `task_outbox_published_idx` on `task_outbox (published_at, id) WHERE published_at IS NOT NULL`) and bumped `PG_RESTORE_VERSION` to `202612260001`.

- Added opt-in per-task claims and heartbeat renewals: `HELIX_TASK_LEASES` on the orchestrator and `HELIX_WORKER_TASK_LEASES=1` on workers, both off by default. Lease enforcement recovers expired and unclaimed deliveries through the outbox and fails runs and linked jobs when the retry budget is exhausted (S5.2c).

- Task results and checkpoints are accepted only for a task's current attempt and, on a claimed task, only from the worker that holds the claim, in every lease mode. Cancelling a run closes its claimed attempt. A claim must come from a registered worker (`tasks.claimed_by` references `workers`); a worker the orchestrator no longer knows registers again. Workers retry a claim whose response was lost and replace a heartbeat stream that stops answering.

- Added 90-day retention for ClickHouse LLM calls, retrievals, and tagged dated span blobs, plus daily batched cleanup of old Postgres checkpoints, published outbox history, and idle worker records (S5.4a). Collector restarts preserve operator TTLs, and the upgrade guide documents what expires when and the partition-by-partition catch-up for older data. The MinIO lifecycle rule matches only tagged dated span keys, so model artifacts never expire. Worker cleanup takes row locks instead of a table lock and requires `tasks.claimed_by` to have a validated, immediate foreign key to `workers` (satisfied by the lease migration, so worker cleanup is active on the migrated schema). Each Postgres table has its own cleanup time budget, and the orchestrator warns when one runs out with rows left. The pinned sandbox pack retains its full restore evidence.

- Finetune checkpoints commit with both job updates. A delayed training checkpoint can fill an empty config without rewinding job status, and embedding jobs expose only the stock worker's training hyperparameters (S5 §5).

- Run submissions return 400 for unroutable workflow names or keyed submitter names longer than 512 bytes. The outbox records invalid legacy pools without attempting a JetStream publish.

- The pinned `demo-v1` sandbox pack restores on the outbox migration. The verifier requires the exact reviewed Postgres version, an empty outbox, and null idempotency keys on restored runs.

- Run and finetune submissions commit task dispatch to a Postgres outbox with JetStream retries. Optional idempotency keys let clients recover the original submission without using another canary slot (S5.2b).

- The orchestrator retries overdue finetune and embedding job updates from committed task results after a failed inline finalization (S5.2a).

- Removed the unused NATS completion subscriber. Workers report results through gRPC `CompleteTask`.
- Documented the approved S5 plan for durable dispatch, task leases, cancellation and retention.

- Helm now defaults to the published 0.2.0 orchestrator, collector and worker images.

- **MinIO mirror, installable chart defaults, REST pool fix.** The two pinned Chainguard MinIO
  images are copied unchanged into `ghcr.io/tomiwaaluko/helix-minio` and `helix-minio-client`
  (`mirror-images.yml`, AGPLv3 notice in `infra/mirror/`), and chart, compose and rehearsal pull
  from there. The chart's app images default to published `sha-*` tags instead of the
  non-existent `0.2.0`. The worker's default pool is now `deep_research`, so REST runs execute;
  **upgrading runs any that were left queued, cancelled ones included**; `infra/helm/README.md`
  says how to skip them.
- **Canary follow-ups from the PR #36 reviews.** The canary worker stops cleanly on SIGTERM
  instead of being killed. The hourly unit now starts the worker, runs the check and stops it, and
  cloud-init installs it, disabled (a pack stack is still refused: see ISSUES.md). The rehearsal
  workflow runs on a change to any file in the canary image. `ocisbx.py` no longer truncates CLI
  errors, and `infra/oci/README.md` says how to recover from an SSH lockout.
- **Sandbox follow-ups from the PR #28 merge review.** The dev-default audit now also rejects the
  NATS and MinIO passwords added by the Helm hardening change, and the rehearsal's image
  availability step checks the pinned Chainguard MinIO images (a test keeps the list in step with
  the compose files).
- **Synthetic canary (SBX-04).** A separate synthetic-only worker path, `sandbox_canary`
  (`worker/helix/worker/canary.py`), and `verify.py live --phases canary`: an operator-side
  `POST /api/v1/runs` on loopback, a labelled run (`submitted_by` "synthetic canary (no model,
  not a live workflow)") that must succeed with the synthetic output contract, appear through the
  read-only edge, and leave `llm_calls` unchanged. Its image holds only the 16 runtime files it
  needs; `rehearse.sh --canary` runs it on smoke stacks only. Hourly systemd templates for the VM
  are in `infra/oci/systemd/` (not installed). No API, schema or proto change.
- **Sandbox review fixes (PR #28).** `ocisbx.py` now enforces 2 OCPU and 12 GB, the current
  Always Free A1 allowance (it allowed 4 and 24, which can bill), passes `--region` with the
  validated home region on every `oci` call and drops `OCI_CLI_ENDPOINT`, and reuses the tagged
  VCN, gateway and subnet when `apply` is retried. The VM's firewall is an `iptables` chain
  instead of UFW, which Oracle says can stop an Ubuntu instance booting; the operator CIDR must
  be IPv4. A `sandbox-pin` CI job checks that `PACK_COMMIT` is still reachable, so the branch
  holding it must be merged with a merge commit. The sandbox turns the orchestrator's metrics
  listener off. Nothing was provisioned.

- **Sandbox rehearsal on hosted runners, Arm64 fit and free-only OCI tooling (SBX-01/03/05).**
  `.github/workflows/sandbox-rehearsal.yml` runs the smoke rehearsal and two clean `demo-v1`
  restores, local images only, on `ubuntu-24.04` and `ubuntu-24.04-arm` and records image
  availability, memory and disk (`scripts/sandbox_footprint.py`). Fix: the staged pack is now
  0755/0444 so the capability-less verifier can read it on a Linux daemon (it failed with
  `PermissionError` on both runners). Results and the provisioning runbook are in
  `infra/oci/README.md`; `infra/oci/ocisbx.py` provisions one Always Free A1 VM and refuses
  anything outside the free allowance. Nothing was provisioned.

- **Sandbox authorization guards (SBX-03).** The effective no-pull check now needs a render that
  exits 0 and holds the complete service map (all 12 services; an empty or partial map is an
  error, not an empty set of violations), and the one-seed-per-run claim first binds the supplied
  env path to the acquired run: canonical `.local/runs/<id>/sandbox.env`, the active lock and an
  active matching ownership record. The pack bytes and the smoke default are unchanged.

- **Sandbox pack review fixes (SBX-03).** A pack run now selects its path from its own env
  (`SANDBOX_PACK_MODE` and the digest), never from the mounted manifest, so a missing, malformed
  or other-format manifest fails closed instead of falling back to the smoke seed or reporting
  `n/a`. The ClickHouse schema check reads flat `system.columns` rows (no tuple serialisation).
  Local-image runs accept only the supported compose command shapes and re-render the effective
  config before `up` and `run`; the one-seed-per-run marker moved into `verify.py compose`. The
  exact comparison treats a missing column as a mismatch, compares `cost_usd` as an exact
  decimal and rechecks the six unwritten Postgres tables empty. The running authored run has no
  telemetry (its root was never claimed): 44 restored model calls, 45 cache entries.

- **Sandbox demo data pack `demo-v1` (SBX-03).** `infra/sandbox/packs/demo-v1/` (about 1 MB):
  420 fictional documents, 24 two-hop questions, 21 `deep_research` runs replayed offline with a
  scripted model through the real workflow, retriever, disk LLM cache and eval harness, three
  authored run states (failed, cancelled, running), a 63-event baseline eval, a finetune and an
  embedding job, the LLM cache and full Postgres and ClickHouse rows. Generation and replay run
  in a network-denied process (`netless.sh`); replay is 45 cache hits, 0 misses and 0 model or
  cost calls. `rehearse.sh --pack NAME --pack-commit SHA` restores it once into a provably
  fresh stack from bytes equal to the pinned reviewed commit's tree, local images only for every
  compose call, and the verifier's new `pack` phase checks every restored row, one timestamp
  anchor and exactly zero uncached spend. The smoke seed and its default path are unchanged.
  New targets: `sandbox-pack`, `sandbox-pack-check`, `sandbox-replay-check`.

- **Sandbox NATS token contract (SBX-02).** Generated secrets now always start with a letter and
  `validate_env` refuses a digit-first `HELIX_NATS_TOKEN`. nats-server parses `$NATS_TOKEN` as a
  config value, so about 7% of random hex tokens (`12e5...`, `7eb9...`) made it exit at startup,
  an intermittent failure. `infra/sandbox/tools/natsconf` reproduces it with the real parser.

- **Local sandbox rehearsal (SBX-02).** New `infra/sandbox/`: a compose overlay, nginx edge
  template, synthetic smoke seed and a stdlib verifier that rehearse a read-only public
  demo entirely on one machine, with no deployment config. Docker Desktop Linux containers
  only: Postgres, ClickHouse and NATS sit on a private internal bridge, and the edge, the
  dashboard, the orchestrator and the verifier share one network namespace, so the app and
  the edge bind loopback and **no port is published and no host networking is used**. The
  overlay requires every credential from a generated, gitignored env file (compose renders
  fail without them; placeholders, dev defaults and weak values are refused everywhere),
  enables NATS auth, and disables Qdrant, Redis and MinIO. Each rehearsal takes an exclusive
  lock and gets its own env file, compose project and ownership labels, resolves and pins
  one local Docker endpoint (only a local Windows named pipe on Windows) before any daemon
  call, and cleans up only its own resources: the owner cleans up with its token, while
  `--down` recovers a run only if Python itself finds the recorded owner process gone, and
  all cleanups are serialized by an OS lock (a cleanup failure is reported and keeps the
  lock). The image build context is an allow-list that denies dotenv, key and
  credential files. The verifier uses the stock `psql` client instead of a hand-written
  Postgres client and scans every asset referenced by every exercised page (including `.otf`, `Link`
  preloads and exact query strings, with parentheses kept inside quoted URLs). On Git Bash
  the owner pid is mapped through `/proc/$$/winpid` and the rehearsal refuses to start if it
  cannot be, and recovery rejects a malformed owner start token even when both records match. The HTTPS default server answers 421 for a foreign Host (nginx routes by Host after the
  handshake) while still refusing unknown SNI, and cleanup takes the project down with every
  profile enabled but without `-v`, then deletes volumes and networks itself by exact name only
  when both its run and project labels match, refusing to touch a volume or network at a
  configured name that lacks either label. Owner pids are bounded to a Windows DWORD, `Link`
  preload targets are parsed exactly, and datastore DSNs are detected even without credentials. Compose
  >= 2.24.4 is required. The edge refuses unknown or
  missing SNI at the TLS layer, answers 421 for any Host other than the canonical
  authority, redirects HTTP to a fixed origin, allows only `GET`/`HEAD`, overwrites
  forwarding headers, strips client auth, rate-limits per IP with a static-asset
  exemption, and replaces upstream 5xx bodies with a fixed 503. `make sandbox-check` runs
  unit tests plus a static audit of the rendered compose config (no Docker daemon);
  `make sandbox-rehearse` runs the live verifier (authenticated datastore probes, listener
  and publication audit, exact-field fixture reads, a typed ClickHouse read, mutation
  refusal with unchanged state, disclosure scan, rate-limit and error-path checks) and is
  meant to be run with operator approval. Infra and docs only; no app, proto or migration
  change, and no CI job yet.

- **Helm and compose upgrade fixes from review of the hardening change.** Upgrading an existing
  install crash-looped NATS, Qdrant and MinIO, because their volumes were written by root and the
  new pods run as uid 1000. A root `fix-ownership` init container (`CHOWN` and `DAC_OVERRIDE` only,
  `fixVolumeOwnership: true`) now hands the files over; compose does the same for `minio_data` with a
  one-shot `minio-permissions` service. `values-prod.yaml` sets `secrets.rejectDevDefaults`, so a
  production render fails unless the API token, gRPC token, Postgres password and MinIO root
  password are all set to non-default values. **Existing production installs on the defaults must
  rotate them** (`infra/helm/README.md`, Upgrading). Worker `/tmp` is capped by
  `worker.tmpSizeLimit` (10Gi). The upgrade command now passes all current credentials, rollback is
  documented, and a `helm-kind-upgrade` CI job upgrades, rolls back and upgrades again with data in
  NATS, Postgres, MinIO and Qdrant.
- **Fix: a graceful worker restart redelivers its tasks at once.** A worker with a free slot had a
  fetch open when it was stopped, and the server redelivered its shutdown `nak` to that dead
  request: the task waited `ack_wait` (30s) and each restart used two of `max_deliver`, so a few
  restarts dropped it. The worker now unsubscribes before it naks. No change to messages, stream or
  consumer settings.
- **Fix: a worker crash no longer loses its task (S5.1).** Workers ack a task only after
  `CompleteTask` returns, keep it alive with `in_progress`, and pull at most 4 at a time from a new
  durable `worker-{pool}-pull` (heartbeats report the real `in_flight`). Delivery is at-least-once,
  up to `HELIX_NATS_MAX_DELIVER` (5) with `HELIX_NATS_ACK_WAIT_S` (30). `finetune_job` is instead
  **at-most-once**: acked before it runs, so a crash or restart leaves it unfinished, with no
  automatic retry until leases exist. A failed report is retried on its own and never re-runs the
  handler. Outage and auth codes (`UNAVAILABLE`, `DEADLINE_EXCEEDED`, `INTERNAL`, `UNKNOWN`,
  `ABORTED`, `CANCELLED`) back off (up to 30s) without limit, so an orchestrator or Postgres outage
  costs no result and no redelivery; auth failures also pause fetching. Only a rejected result
  (`INVALID_ARGUMENT`, or `RESOURCE_EXHAUSTED` when oversized) is resent once as `failed`; if that
  or any other code is rejected the message is dropped, leaving the task unfinished. A lost
  `finetune_job` result is logged (`UNREPORTED at-most-once result`) to reconcile by hand; durable
  recovery is S5.2. A stalled Redis no longer stops the keepalive: each Redis call for a delivery
  is abandoned after a sixth of `ack_wait`.
  **Orchestrator change:** `CompleteTask` store errors are no longer all `INTERNAL`: an unknown task
  is `NOT_FOUND`, a Postgres data error `INVALID_ARGUMENT`, anything else `UNAVAILABLE`. Upgrade the
  orchestrator with or before the workers: a new worker retries an old orchestrator's `INTERNAL`
  without limit.
  The Helm worker Deployments now use the `Recreate` strategy. Upgrade: **stop old workers before starting new ones.** The new consumer
  resumes after the old `worker-{pool}` ack floor, then deletes that consumer.
  **Rollback warning:** a pre-S5.1 worker recreates `worker-{pool}` and replays the pool's whole
  history. Drain, stop the workers and purge the pool's subject first: see "Rolling back the
  workers" in `infra/helm/README.md`.
  Open limit: deleting `worker-{pool}-pull` on a live stream replays the pool's whole history,
  `finetune_job` included. No proto or schema change.
- **Fix: the image applies a checkpoint's saved input limit (S1.7 phase B).** Strict loading now
  restores `model_max_length` from the validated `tokenizer_config.json` (refused unless it is an
  integer from 1 to the baked limit), so inputs over the trainer's 512 tokens embed as they do in
  host mode. The worker image's `latest` tag now moves only for the highest `vX.Y.Z` tag.

- **Worker CPU image and strict checkpoint loading (S1.7 phase B).** `infra/worker/Dockerfile` builds `ghcr.io/tomiwaaluko/helix-worker` (linux/amd64, CPU) from a tracked-files-only context: one hash-locked dependency set (`worker/requirements/linux-cpu.txt`, wheels only, `--require-hashes`), and only the reviewed model revisions in `infra/worker/models.lock.json` (BAAI/bge-reranker-base 2cfc18c, nomic-embed-text-v1.5 e9b6763, nomic-bert-2048 modeling code 7710840), each file checked against the live Hub tree and the lock (SHA-256 for LFS files, git blob id otherwise); no pickle or ONNX files. Nomic's `auto_map` is pointed at the baked code, and the remote-code module cache is warmed at build time with no network and left root-owned. `/opt/helix` (venv, app, models, module cache, policy marker) is root-owned and closed to group/other writers; the worker runs as uid 10001. `GOLDEN_CHECKPOINT_SCHEMA` is now the exact output of a real trainer run in the image (the copied `.py` files pinned to the reviewed bytes, `modules.json` pinned as a document), and `Embedder` applies checkpoints with `apply_embedder_checkpoint`: the validated tensor bytes are parsed in memory and loaded with `strict=True` after a name/shape/dtype pre-check. New `python -m helix.worker.startup_check` (strict policy active, baked bytes match the build manifest, embedder and reranker load, with every connection and name lookup refused in-process). `.github/workflows/worker-image.yml` verifies the image layout, runs the startup check and a train, save, strict-reload round trip with `--network none`, and publishes only from master pushes and `v*` tags. The image marker is now inspected by no-follow `stat` before it is opened.

- **Worker model policy for the image (S1.7 phase A).** New `helix/tools/model_policy.py`; `Embedder`, `Reranker` and the trainer's base-model load now go through `load_model`. The strict policy is selected only by the fixed image marker `/opt/helix/policy/strict` (no environment variable selects or relaxes it): opened descriptor-relative with no-follow from `/`, every directory and the file owned by uid 0 and closed to group/other writers, a regular single-link file with exactly `image-strict-v1\n`, and the worker must not run as uid 0. A missing path component means host behavior even under a writable or foreign-owned ancestor (constructor calls unchanged); a marker that exists but fails any check raises. In image mode the constructor gets only a fixed baked location plus `trust_remote_code` from the baked spec and `local_files_only=True`, and `HF_HUB_OFFLINE=1` and an absolute `HELIX_MODELS_DIR` are required. A checkpoint is validated as fixed-schema data before any constructor (no-follow reads from `HELIX_MODELS_DIR`, regular single-link files, each read request bounded by the remaining per-file and total budgets, finite JSON numbers only, unknown entries rejected) and is never reopened by the loader. The golden checkpoint schema and a checkpoint applier do not exist yet, so every checkpoint load is refused in image mode. No Dockerfile, Makefile or dependency change.

- **Helm chart: datastore auth, pod hardening and real worker data mounts (S4.2, S4.3, S4.4,
  S4.5b, S1.6 chart half).** NATS now refuses anonymous clients: the chart renders a
  `nats.conf` with an `orchestrator` and a `worker` user, each limited to the subjects it uses
  (only the orchestrator may publish dispatch subjects or create the `HELIX_TASKS` stream; workers
  may only bind and ack their consumers). Redis runs with `requirepass`. Clients get a scoped MinIO
  user (`helix-app`: object read/write and listing on the three Helix buckets, no bucket creation,
  deletion or admin) made by a post-install/post-upgrade hook Job; root stays with the server.
  Credentials reach clients through the existing `NATS_URL`, `REDIS_URL` and `S3_*` variables
  (orchestrator and workers now read different Secret keys for `NATS_URL`). Empty passwords are
  generated once and reused on upgrade. Every pod runs non-root with `RuntimeDefault` seccomp, no
  privilege escalation and all capabilities dropped (read-only root filesystem except ClickHouse),
  and NetworkPolicies deny ingress except from the components that use each service and limit
  datastore egress to DNS (`networkPolicy.enabled`). Workers mount `worker.data.existingClaim` at
  `/data` (`HELIX_DATA_DIR`); the finetune pool's models dir can be an existing claim or a
  chart-made PVC, and the research pool gets a writable `/models`. Compose gets the same NATS users,
  Redis password and scoped MinIO user (`minio-init`); `make orchestrator`/`worker`/
  `test-integration` use them. `dispatch.NewClient` no longer prints the NATS password in its
  connect error. The MinIO images are Chainguard's, pinned by digest, because `minio/minio` and
  `minio/mc` left Docker Hub. New `helm-kind` and `compose-auth` CI jobs; upgrade notes in
  `infra/helm/README.md` ("Upgrading to the hardened chart").
- **Add: `images` workflow (S1.7).** Builds orchestrator, collector and dashboard images on native linux/amd64 and
  linux/arm64 runners, runs the offline image smoke and a connected startup test against Postgres 15, ClickHouse 24.3
  and NATS 2.10 that sends one OTLP span through the collector and finds its ClickHouse row, and publishes the tested
  images to `ghcr.io/tomiwaaluko/helix-*` as multi-arch manifests only on pushes to `master` and `v*` tags.
- Omit ClickHouse connection URLs from startup logs and mask credentials in tested database and NATS startup errors.
  Redaction also covers each entry of a comma-separated `NATS_URL`, percent-decoded passwords, credential-like query
  values and `S3_ENDPOINT` in MinIO client errors.
- Rename `infra/docker/Dockerfile.go` to `Dockerfile.golang` so `go build ./...`, `go vet ./...` and golangci-lint stop
  parsing it as Go source.

- **Add: local container images for the orchestrator, collector and dashboard (S1.7, Go and web part).**
  `infra/docker/Dockerfile.golang` (targets `orchestrator`, `collector`) and `Dockerfile.web` build static Go
  binaries and a pruned `next start` runtime from digest-pinned official bases (`golang:1.25-alpine3.24`,
  `alpine:3.24`, `node:22-alpine3.24`). Each runs as numeric `10001:10001` with an exec-form entrypoint
  (`/app/orchestrator`, `/app/collector`, `next start -H 0.0.0.0 -p 3000`); the orchestrator image carries
  `/app/migrations` with `WORKDIR /app`. Per-Dockerfile allow-list ignore files keep `data/`, `evals/`, `worker/` and
  credentials out of the build contexts, and builds run through `scripts/image_build.sh`, which resolves HEAD once
  and builds from `git archive` of that commit (roots plus the Dockerfile and its ignore file), verifying regular
  blobs, safe archive members, exact directories and exact blob IDs before docker runs, with BuildKit forced; uncommitted and
  untracked files cannot reach a build. New `make images`, `image-orchestrator|collector|web`, `image-check`
  (static and offline, no daemon) and `image-smoke` (`scripts/image_smoke.sh`: the real entrypoints fail fast
  without services, loopback-only web publish, ordinary Host checks; positive-integer deadlines, per-run
  ownership labels, verified and retried removals, bounded retried discovery of lost creates by run label, unrecovered or
  unconfirmed containers reported with a non-zero exit). On
  Windows use Git Bash (`IMAGE_BASH` selects it per command; the tests find it themselves). Local tags only: no
  registry login, push, Helm or app/API/dependency changes, and the worker image
  is not part of this change. See `infra/docker/README.md`.
- **Prometheus metrics for the orchestrator and collector (S5.6).** Each serves an unauthenticated
  `/metrics` on loopback by default (`:9464` and `:9465`, `HELIX_METRICS_ADDR`, `off` disables):
  task publishes and completions, task queue depth per consumer, and collector rows written,
  dropped, failed flushes and buffer depth. New dependency `prometheus/client_golang` v1.24.1.
  Workers, Helm and dashboards are not covered.
- **Security: the worker gRPC API now requires a shared token (S4.1).** Workers send
  `HELIX_GRPC_TOKEN` as bearer metadata on every call, and server TLS is optional
  (`HELIX_GRPC_TLS_CERT_FILE`/`KEY_FILE`, `grpcs://` plus `HELIX_GRPC_TLS_CA_FILE` on the worker).
  Behaviour change: the orchestrator no longer starts on a non-loopback `BIND_ADDR` without the
  token, and workers need it to reach a non-loopback orchestrator, so set it on both sides before
  upgrading (Helm: `secrets.grpcToken`). Received messages are capped at
  `HELIX_GRPC_MAX_RECV_MSG_BYTES` (4 MiB), and `CompleteTask` accepts only `succeeded` or `failed`.
- **Fix: a finished finetune task is finalized from its stored linkage, in one transaction (S1.5).**
  After `CompleteTask` accepts a result, `FinalizeFinetuneJob` resolves the finetune job through
  task -> run -> `finetune_jobs.run_id` and the embedding job through
  `embedding_jobs.finetune_job_id`, and writes both in one short transaction (run, task, finetune
  job, embedding job lock order, as in S1.4). Before, the embedding job was found through
  `output_json.job_id`, which the worker controls, and the two writes were separate statements
  that could half-apply. Valid outcomes keep their finetune status and raw `outcome`
  (`promoted`, `archived`, `no_failures`, `no_triplets`); the embedding job becomes `promoted` for
  `promoted` and `archived` for the other three, with the worker's metrics plus the raw `outcome`.
  An accepted `succeeded` result that is not a usable outcome (no output, valid JSON that is not
  an output object or has a field of the wrong type, a `failures` or `triplets` outside the
  Postgres `INTEGER` range 0..2147483647, a missing or empty outcome, or an unsupported one,
  including the former default `done`) no longer leaves either job pending: both become `failed`
  (no new status), the embedding job's `metrics.reason` is a store-owned code
  (`missing_output`, `malformed_output`, `missing_outcome`, `unsupported_outcome`), the finetune
  job's `error` is `incomplete result: <code>`, and a readable raw outcome is kept. Worker metrics
  are kept only when the whole output is well-typed, and then a `reason` the worker sent moves to
  `metrics.worker_reason`. An explicit `null` `before_recall` or `after_recall` is malformed, not
  zero. The outcome is read once, from
  the exact `outcome` key (case-variant keys such as `Outcome` are ignored), and sets the
  status, raw outcome, metrics and promotion together. `config`, `gate`, `paired` and `deltas` stay
  opaque: any valid JSON is stored as sent, except that a `null` or absent `config` is stored as
  `{}`. Invalid JSON is rejected by the JSONB `tasks.output`
  column before the completion is accepted (the worker gets an error and may retry), so it never
  reaches the finalizer. Behaviour change: an empty
  outcome used to finish as `done`, and an unrecognised one was stored as the finetune status.
  Every failed embedding job (failed task or incomplete result) records
  `metrics.reached_evaluating`, true when its stored phase before the write was `evaluating`. The
  canary count counts a failed job whose embedding job is `failed` with
  `reached_evaluating = true`, alongside the legacy `evaluating` shape, so existing rows count as
  before. A repeat or late finalization changes nothing, a cancelled job is still refused, and a
  result with no linked finetune job is a no-op. The write is still after the completion commits,
  so if it fails the task stays complete and the jobs stay in flight (logged); durable
  reconciliation is S5.2. It runs on its own 10-second context, so a worker that disconnects
  after the commit cannot cancel it. A checkpoint sets an embedding job's status only to `mining`,
  `training` or `evaluating`. The orchestrator now exits at startup if it cannot open the finetune
  job store, instead of running without finalization. No migration, proto, REST or worker
  change.
- **Fix: cancelling a run now holds, and says what happened (S1.4).** `POST
  /api/v1/runs/{id}/cancel` returns the same 200 for a first and a repeated cancel, 404 for an
  unknown run, 409 (`run already finished`) for a run that already succeeded or failed, and a
  generic 500 otherwise (behaviour change: it used to return 200 for an unknown or a finished run, and 500
  for a malformed ID). Cancel runs in one transaction that locks the run, then its tasks, then the linked
  finetune and embedding jobs (stored linkage, not the task payload): unfinished tasks become
  `cancelled`, succeeded, failed and dead tasks and their attempt history are left alone, the
  finetune job becomes `cancelled`, and an in-flight embedding job becomes `failed` with
  `metrics.reason = "cancelled"` (existing metrics kept; no enum migration). `CompleteTask` now takes
  the run lock before the task lock and returns `superseded`, writing nothing, when the task is
  succeeded/failed/cancelled/dead or its run is terminal, so a late result can no longer revive a
  cancelled run and cancel and complete can no longer deadlock. Checkpoints (the stored state
  and its timestamp, and the embedding job phase) and the job finalizers cannot overwrite a
  cancelled job; a late `Checkpoint` is acknowledged and ignored, and the embedding finalizer is
  refused by the embedding row's own cancellation marker. `POST /api/v1/finetune-jobs` creates the job, run,
  task and embedding row and links them in one transaction before dispatching, so a failed
  submission publishes nothing and a committed one is always cancellable.
  `GET /runs/{id}`, `/runs/{id}/trace`, `/finetune-jobs/{id}` and `/embedding-jobs/{id}` return 404
  only for a missing row and a generic 500 for a failed lookup (503 when unconfigured, unchanged).
  A 500 from cancel is ambiguous if the commit acknowledgement was lost, so clients should refetch
  or retry (cancel is idempotent). The dashboard shows the 404/409/500 reason on the run page,
  refetches the run after any cancel outcome, and shows the cancel error at once, keeping it
  visible even if that refetch is slow or fails. Jobs created at the same instant on one eval
  split now count each other: creation is serialized per split with a transaction-scoped advisory
  lock, in both `CreateFinetuneJob` and `SubmitFinetuneJob`, so the promotion gate's canary-reuse
  count no longer undercounts under concurrency. Rollout caveats (drain old writers, legacy
  cancelled runs are not reconciled, rollback restores the old write behaviour, the commit and
  publish gap) are in `docs/api.md` and `ISSUES.md`. No migration, proto or worker change; a
  running worker is not interrupted.
- **Test fix: S3 resolver refusal test no longer inherits `S3_ENDPOINT`.**
  `test_an_s3_checkpoint_without_an_artifact_store_is_refused` now pins the env with
  `monkeypatch` and runs with the endpoint absent and with a dummy inherited one. Test-only.
  The local dense S2.4 run `99250e7c` at 7296bf7 (real Nomic, Qdrant, MinIO) passed with 0
  mismatches; hybrid, worker/Postgres parity and training lift are not covered.

- **Host validation on the dashboard (S4.6c).** `web/middleware.ts` now gates every
  request on the `Host` header before the CSRF guard: the hostname must be a
  loopback name (`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`, any port) or a
  comma-separated entry in `HELIX_TRUSTED_HOSTS`, else 403 JSON. This is the
  DNS-rebinding defense queued since S4.6b: a rebound attacker origin sends
  `Host: <attacker name>`, which the allowlist rejects on reads and writes alike.
  `kubectl port-forward`, SSH tunnels and `localhost` keep working because ports
  are not checked; LAN IPs and custom names need an explicit `HELIX_TRUSTED_HOSTS`
  entry. Non-local exposure stays unsupported until auth lands (OIDC/ingress basic
  auth still deferred). Web only; no backend, proto or schema change.
  `next` and `eslint-config-next` move from 14.2.5 to 14.2.35 because 14.2.5
  let a request with `x-middleware-subrequest` skip the middleware
  (CVE-2025-29927).

- **Private-network-only defaults (S4.6b).** Compose now publishes every port on
  `127.0.0.1`, `next dev`/`next start` bind `127.0.0.1`, and the orchestrator and
  collector listen on the new `BIND_ADDR` env (default `127.0.0.1`; the Helm chart sets
  `0.0.0.0` in pods so ClusterIP Services still reach them). Docs record the supported
  local access path (`localhost`, `kubectl port-forward`) and the constraint that
  non-local exposure waits on Host validation; OIDC and ingress basic auth stay
  deferred.

- **CSRF guard on the dashboard BFF (S4.6b).** New `web/middleware.ts` covers every
  mutating `/api/*` method: a present `Origin` must match the `Host` header (host and port) and
  `Sec-Fetch-Site: cross-site` is rejected (403 JSON); a present `Content-Type` must be
  `application/json` (415 JSON), which a cross-site form or simple request can never
  send. Requests with no `Origin` pass, preserving non-browser clients; safe methods are
  unguarded. Web only; no backend, proto or schema change.

- **Fix: the dashboard only links http(s) URLs (S4.6a).** A new `safeHref` helper
  (`web/lib/utils.ts`) passes a value through only when it parses as an absolute `http:` or
  `https:` URL. The embedding-jobs `artifact_uri` cell links only through it, so a
  `javascript:`, `data:` or unsigned `s3://` value shows as plain text. The trace view now offers
  "Load payload" for the `*_uri` attributes the orchestrator presigns (`prompt_uri`,
  `completion_uri`), not only `*_url`, behind the same allow-list; it also accepts `http:`
  presigned URLs from the local MinIO. Web only; no backend, proto or schema change.

- **Add: canary reuse accounting in the promotion gate (S3.3).** Each judged candidate leaks a
  little of the canary into the next choice, so a pass on a much-reused canary is less
  trustworthy. `metrics.gate` now records `canary_uses` (this job included), `max_canary_uses`
  (`HELIX_GATE_MAX_CANARY_USES`, default 5), `canary_reuse_exceeded` and the canary file's
  `canary_sha256`. Past the limit the gate logs a warning; it never refuses, archives or changes
  the decision. The orchestrator counts earlier `finetune_jobs` on the same `eval_split` (except
  `no_failures`, `no_triplets` and jobs that failed before the `evaluating` phase; in-flight jobs
  count) and sends `canary_uses` in the task input; a malformed count is recorded as unknown; the fields reach `embedding_jobs.metrics` through the existing gate passthrough.
  The CLI counts earlier jobs in its `--db` that judged a file with the same sha256. No schema or
  proto change.

- **Add: an optional regression budget in the promotion gate (S3.2).** `HELIX_GATE_MAX_HIT_TO_MISS`
  caps the canary questions that go from a hit to a miss, and
  `HELIX_GATE_MAX_HIT_TO_MISS_LEXICAL_ONLY` and `..._SEMANTIC_MISMATCH` cap them per failure
  signature. Those are the only labels `classify()` gives a question with no gold retrieved, so
  any other `HELIX_GATE_MAX_HIT_TO_MISS_*` name (a typo, `MULTI_HOP_MISS`, `AMBIGUOUS`) fails at
  startup instead of leaving the gate without a budget. Over budget archives with
  `reason: regression_budget` and no alias swap. Both are unset by default, so a borderline lift
  still promotes: a budget of 0 would archive the recorded B3 (3 Hit->Miss), B4 (4) and B5 (4)
  canaries. `metrics.gate` always lists the Hit->Miss questions (`question_id`, and the
  `classify()` signature of the after-arm miss) and reaches `embedding_jobs.metrics`.

- **Change: the promotion gate requires a significant paired lift (S3.1).** A candidate used to
  promote on any positive mean recall@10 difference. It now promotes only when all of these hold
  at one test level `alpha` (default 0.10): at least `min_n` canary questions (default 30), the
  paired bootstrap `1 - alpha` CI's low end above `min_effect` (default 0.0), and more questions
  improved than regressed with an exact two-sided sign-test p below `alpha`. Expect fewer
  promotions: a mean-positive but non-significant candidate and any canary under 30 questions now
  archive (`reason: not_significant` or `canary_too_small`). The recorded BRIGHT B3, B4 (p=0.052)
  and B5 canaries all still promote. Configure with `HELIX_GATE_ALPHA`, `HELIX_GATE_MIN_N` and
  `HELIX_GATE_MIN_EFFECT` (worker and CLI; a bad value fails at startup). `metrics` gains `gate`
  (rule, parameters, each check, verdict), `paired` (CI, bootstrap and sign-test p, flips) and
  `deltas`. The finetune worker's task output carries them with `reason`, and the orchestrator
  now copies all four into `embedding_jobs.metrics` (it copied only the before/after means).
  `finetune_jobs` has no metrics column, so the decision lives in the linked embedding job.
  `HELIX_GATE_MIN_EFFECT` must lie in (-1, 1). The bootstrap now uses 10k resamples. The statistics moved to
  `helix.rag.promotion.stats`; `scripts/analyze_canary_flips.py` imports them and its output is
  unchanged.

- **Fix: serving uses the promoted embedder (S2.4).** After a promotion, research workers and
  `helix eval`/`run` embed queries with the candidate checkpoint the alias now points at, within
  a 60 s cache TTL, and search that concrete collection. Rolling the alias back restores the base
  embedder. Each candidate collection records its checkpoint's `checkpoint_uri`. The worker uploads
  the checkpoint before the canary and does not promote without an artifact store (`archived`,
  `reason: no_artifact_store`). The canary's "before" arm uses the same resolver. A search whose
  cached collection was pruned after a swap re-reads the alias and retries. In the research
  worker, a failed load keeps serving the current pair and retries after 5 s; canaries and the
  CLI fail instead of measuring a superseded model. Local checkpoints must sit under the models
  dir: `helix eval` and `helix run` take `--models-dir` (default `HELIX_MODELS_DIR`) like
  `helix finetune`, whose mining and canary retrieval use its own `--models-dir`. Existing
  installs whose alias points at a candidate promoted before this fix must reset the alias to the
  base collection (see ISSUES.md); the resolver refuses such a candidate.

- **Fix: production finetune jobs mine real traces into training (S2.3).** Seeded with
  `deep_research` runs of train questions whose gold was missed, a job now gets past
  `no_failures` and reaches `training`. Each question is judged by its newest run that did not
  fail and has retrievals: a run that errored partway no longer fakes a miss. Both miner queries
  read only the last 14 days (`mine_window_days` in the task input, checked before any work).
  At most 10k distinct questions are read, and the miner logs a warning when it hits that limit.
  Retrievals are fetched only for those runs' traces, capped per trace. Canary retrievals of a
  finetune job were already never mined: they sit in the job's own trace, which has no
  `deep_research` span. Queries run with `max_execution_time`. ClickHouse credentials in
  `CLICKHOUSE_HTTP_URL` are sent as basic auth and no longer appear in error messages. Triplets
  and the miner use the train config's `negatives_per_query`. The `training` checkpoint now fires
  only once there are triplets. New tests: an un-mocked miner → triplets test, a worker test that
  patches only training and promotion, and ClickHouse integration tests that seed the rows the
  collector writes and cover failed runs, runs without retrievals and the question limit. The
  finetune integration test fails on `no_failures` once it has seeded traces, and deletes them
  afterwards.

- **Fix: the default embedder loads and trains on a fresh install.** `worker/pyproject.toml` now
  declares `transformers<5.17`. Without it, a fresh install pulls in transformers 5.27.1, and the
  Nomic Embed v1.5 remote code fails on a method transformers 5.17.0 removed, which broke indexing,
  query embedding and fine-tune training. The model is unchanged. A new download-free test checks
  that the method the remote code calls is still there.

- **Fix: the ClickHouse miner reads saved retrieval results.** `mine_from_clickhouse` kept a
  `retrievals.results` entry only when it was a list, but ClickHouse (22.6+, including the 24.3
  we run) returns named tuples in JSONEachRow as objects (`{"passage_id", "score", "rank"}`). It
  dropped every result, so each mined example looked like a failure with no hard negatives, even
  when the gold doc was retrieved. It now reads the object shape and pins it per query
  (`output_format_json_named_tuples_as_objects=1`), so a server setting cannot bring the list
  shape back. A `null` score (how ClickHouse writes NaN) reads as 0 instead of aborting the
  mining. The unit tests mock the object shape.

- **Fix: the collector writes retrieval and LLM-call rows again.** Every row was rejected before
  it reached ClickHouse (`retrievals` lacked `gold_passage_id`/`recall_at_k` in the Go row;
  `cost_usd` was a `float64` for a `Decimal(10, 6)` column), so `/retrievals`, `/llm-calls` and
  the miner saw nothing. `GET /llm-calls` also could not scan `cost_usd`; it now reads it as a
  float. The collector rounds `cost_usd` to the column's 6 decimals (the driver would truncate),
  and the retrievals insert names its columns so `gold_passage_id`/`recall_at_k` take their table
  DEFAULTs. No schema change. `recall_at_k` is never computed yet, so `/retrievals` shows it as a
  red `0` on every row; telling "not computed" apart needs a schema or API/web change. A new `clickhouse` CI job runs the ClickHouse integration tests, which
  now fail on any writer error. `github.com/shopspring/decimal` (already in the module graph via
  clickhouse-go) is now a direct dependency.

- **Fix: worker spans reach the collector as one trace per run.** The worker configures OTel
  from `OTEL_EXPORTER_OTLP_ENDPOINT` (it never did), and `make worker` points it at
  `make collector` (`localhost:4317`; set it empty to disable). Each task runs inside a
  `deep_research` / `finetune_job` workflow span that joins the run's `trace_id`, with the
  question as an attribute; retrieval and LLM spans are its children and carry `run_id`,
  `task_id`, `worker_id` and `attempt_number`. `current_eval_run_id` became `current_task_meta`
  (the harness sets its `run_id`). Unset endpoint or a down collector: the worker runs as before,
  and failed exports are dropped. Exit waits at most 3 s to flush spans (the SDK hook could hang
  ~30 s on a down collector), SIGTERM exits like Ctrl-C so the last batch is flushed, and
  `task_attempts.span_id` is now the workflow span's id. A non-hex run `trace_id` logs a warning. Compose ClickHouse now has a `helix`/`helix` user, which
  `make orchestrator` and `make test-integration` (including its `CLICKHOUSE_HTTP_URL`) use; host
  clients could not log in before.

- **Security: presigning is scoped, and S3 credentials have no fallback.** The trace endpoint
  presigns a span attribute only when its key ends in `_uri` and the value is
  `s3://<S3_BUCKET_BLOBS>/` with a key under `YYYY/MM/DD/` or `artifacts/` (what the worker
  writes); any other value, such as a question that is an `s3://` URI, is returned as text.
  It presigned every `s3://` value, in any bucket. Embedding-job `artifact_uri` is presigned only
  under `artifacts/`. The Go presigner and the worker's `BlobStore` no longer fall back to the
  compose MinIO credentials: with `S3_ENDPOINT` set and `S3_ACCESS_KEY`/`S3_SECRET_KEY` empty,
  the orchestrator and the worker exit at startup (the worker with one line, no traceback). New
  `S3_PUBLIC_ENDPOINT` sets the host presigned URLs are signed for. The orchestrator now reads
  `S3_REGION` (default `us-east-1`) and signs for it without asking MinIO; set it there too for
  any other region. Empty `S3_BUCKET_BLOBS`/`S3_REGION` count as unset in the worker, as in Go.
  `make test-integration` passes the compose credentials.

- **Fix: finetune splits are names, and the job loads its labelled data.** `train_split` and
  `eval_split` must match `^[a-z0-9_]+$` and may not contain `holdout`, even with
  `HELIX_HOLDOUT_UNLOCK=1` (`POST /api/v1/finetune-jobs` returns 400; the worker refuses them
  too). They were arbitrary worker file paths. The worker resolves its BM25 index, corpus,
  `datasets/<split>.jsonl` and models dir from one root, `HELIX_DATA_DIR` (default: the repo's
  `data/`, independent of the CWD; `BM25_PATH`, `HELIX_CORPUS_PATH` and `HELIX_MODELS_DIR` still
  win). The models dir now defaults to `<data root>/models`, not `~/.helix/models`. A missing file
  fails with one readable line. Each job loads the train split and the corpus in a thread and passes
  them to the miner and `build_triplets` (it passed `[]` and `{}`, so it could never mine a failure).
  `make worker` links `data/datasets` to the tracked `evals/datasets`.

- **Fix: the finetune worker now promotes the same way as `helix finetune`.** The hybrid canary
  moved to `helix/rag/promotion/backends.py` and both paths use it (the worker was dense-only).
  The worker evaluates and swaps the job's `corpus_alias` (it swapped `corpus.active`), trains
  with the shared `DEFAULT_TRAIN_CONFIG` (`batch_size` 4, not 16), resolves `HELIX_MODELS_DIR`
  to an absolute path, and runs training and corpus embedding in threads so heartbeats keep
  flowing. Promotions on one alias are serialized (Redis lock with renewal, or a per-process
  `asyncio.Lock`). The throwaway SQLite store is gone (`promote_candidate`'s `store` is
  optional). The local checkpoint is deleted after upload, and archived candidate collections
  beyond the newest 3 for the job's alias are pruned (never an alias target; points now carry
  `alias` and `indexed_at`). A worker runs one training at a time, refuses a non-UUID `job_id`,
  loads the canary models in a thread before taking the lock and frees them before the next
  training starts, and a Redis error after the swap is logged instead of failing the job.

- **API hardening and chart wiring.** Unauthenticated `GET /readyz` (Postgres ping only; `503`
  with no internal detail), and the chart's orchestrator readiness probe now targets it. The
  orchestrator's NATS client reconnects forever (the default gave up after ~2 minutes), and
  `/healthz` fails only if that connection is permanently closed. Request bodies are capped at
  1 MiB (`413`), and the bearer token is compared with `subtle.ConstantTimeCompare`. Worker
  `--models-dir` reads `HELIX_MODELS_DIR` and defaults to `~/.helix/models`; the chart's finetune
  pool sets it to an emptyDir at `/models`. Chart sets `HELIX_ENV=production` on both worker pools
  (disables the LLM response cache) and moves Qdrant to `v1.12.0` (compose's version; the code
  needs the Query API from 1.10; existing PVCs must step through 1.10.x and 1.11.x).
  `helm-lint.yml` asserts the probes, env, volume, and image.

- **CI gate + Postgres store harness.** New `.github/workflows/ci.yml` runs Go (build, vet, test,
  `go mod tidy` check, golangci-lint), Python 3.12 (ruff, `mypy --strict`, pytest) and web (lint,
  test, build) on every PR, plus the store tests against a `postgres:15` service. The jobs are not
  required yet; master's existing reds are listed in `HANDOFF.md`. The store tests and
  `TestRunMigrations_FreshDatabase` now share `HELIX_TEST_DATABASE_URL` (the latter no longer reads
  `DATABASE_URL`), migrate throwaway schemas with golang-migrate, and run via `make test-store`.

- **Fix: orchestrator migrations never ran.** golang-migrate only loads `*.up.sql`, so
  `runMigrations` found nothing and the orchestrator exited at startup with
  `first .: file does not exist`. Postgres migrations are renamed to `*.up.sql` (contents
  unchanged). New guards: `TestMigrationFilenames` (unit) and `TestRunMigrations_FreshDatabase`
  (`-tags integration`, now part of `make test-integration`). Databases migrated by hand need a
  `schema_migrations` baseline row; see `docs/data-model.md` "Migration policy".

- **Fix: small production bugs from the gap audit.** Worker IDs now come from
  `gen_random_uuid()` (the unpadded `%x%x` ID was rejected as a UUID ~23.5% of the time) and
  generated run trace IDs are 32-hex W3C IDs. Unauthenticated `GET /healthz` for the Helm probes.
  Worker reads `--orchestrator`/`--nats` from `HELIX_ORCHESTRATOR_GRPC_URL`/`NATS_URL`; the chart
  sets the gRPC URL and mounts `CLICKHOUSE_HTTP_URL` on finetune workers; NATS (Helm + compose)
  enables its 8222 monitor port. `CompleteTask` treats a cancelled task as superseded.
  `UpdateEmbeddingJobPhase` joins through `finetune_jobs.run_id` (it referenced missing columns),
  and migration `202612150001` adds `no_failures`/`no_triplets`/`done` to `embedding_job_status`.
  New Postgres-backed store tests (`go test -tags integration ./internal/store/...`).

- **M10-deferred: Model-artifact upload + presigned download.**
  The trained checkpoint is now tar+gzipped and uploaded to MinIO
  (`s3://helix-blobs/artifacts/<job_id>.tar.gz`) via the new `BlobStore.put_artifact`;
  the worker returns the URI in `FinetuneTaskOutput.artifact_uri`, the gRPC hook writes it
  to `embedding_jobs.artifact_uri` (COALESCE-guarded), and `GET /api/v1/embedding-jobs[/{id}]`
  presigns any `s3://` artifact URI to an HTTPS GET URL (reusing the trace endpoint's
  `attrPresigner`). The `/embeddings` dashboard gains an Artifact download column. No-op when
  `S3_ENDPOINT` is unset (degrades to no artifact). Tarring runs in a worker thread.
  1 new Python worker test, 1 new Go handler test.

- **M10-deferred: TrainConfig captured into embedding_jobs.config.**
  `FinetuneTaskOutput` gains a `Config json.RawMessage` field; Python worker adds
  `"config": train_result.config.to_dict()` to the return dict; `UpdateEmbeddingJobOutcome`
  accepts and writes `configJSON` to `embedding_jobs.config` (falls back to `{}` on no-training
  paths). The actual hyperparameters (lr, batch_size, epochs, seed, etc.) are now stored and
  visible via `GET /api/v1/embedding-jobs/{id}`.

- **M10-deferred: Intermediate embedding-job phase statuses.**
  `emit_task_checkpoint(phase)` public helper in `remote_engine.py` uses a ContextVar
  (`_current_task`) set around each handler invocation, letting workflow code emit
  mining/training/evaluating status transitions without carrying a task_id parameter.
  `_run_finetune_job` calls it at each phase boundary. Go: `UpdateEmbeddingJobPhase`
  on `PostgresEmbeddingJobStore` (JOIN tasks→runs→workflows to locate the row);
  gRPC `Checkpoint` handler parses `{"phase":"..."}` from state bytes and calls it
  best-effort. Real-time phase visibility in `GET /api/v1/embedding-jobs/{id}`.

- **M11-polish: Helm HPA, PodDisruptionBudget, Ingress + helm-lint CI.**
  Added optional `orchestrator-hpa.yaml` (autoscaling/v2 HPA), `orchestrator-pdb.yaml`
  (policy/v1 PDB), and `ingress.yaml` (networking.k8s.io/v1) templates, all gated behind
  `enabled` flags (off by default; `values-prod.yaml` enables HPA 2–6 + PDB). New
  `.github/workflows/helm-lint.yml` runs `helm lint` + `helm template` for both default and
  prod values on any `infra/helm/**` change.

- **M11: Helm/Kubernetes deployment charts.**
  `infra/helm/helix/` — production-ready Helm chart (v0.2.0) covering all nine stack
  components: orchestrator, collector, worker×2 (research + finetune_job pools), postgresql,
  nats, clickhouse, redis, minio, qdrant. Chart.yaml, values.yaml (dev defaults),
  values-prod.yaml (higher replica counts + resource requests/limits + storageClassName),
  _helpers.tpl (fullname/labels/selectorLabels + URL derivation helpers), NOTES.txt
  (post-install instructions), secrets.yaml (single Secret with all connection strings),
  9 Deployment/StatefulSet templates + paired ClusterIP+headless Service templates,
  `infra/helm/README.md` with install, first-time-setup, and upgrade instructions.

## v0.2.0 — 2026-06-15

Vertical slice complete through M10: Go control plane, full observability pipeline
(spans, traces, evals, retrievals, LLM calls, embeddings), and the production
mine→train→promote failure-miner loop. Research thesis demonstrated on BRIGHT biology
(recall@10 0.253 → 0.343, +0.090, sign-test p=0.041).

- **M10: Wire embedding_jobs into production.**
  Migration `202606160002_embedding_jobs_finetune_link.sql` adds `finetune_job_id UUID REFERENCES finetune_jobs(id) ON DELETE SET NULL`
  and index to `embedding_jobs`. Go: `internal/store/embedding.go` (`EmbeddingJobStore` interface + `PostgresEmbeddingJobStore`);
  HTTP routes `GET /api/v1/embedding-jobs`, `GET /api/v1/embedding-jobs/{job_id}`; narrow `embeddingJobStorer` interface in handler,
  `WithEmbeddingJobs` setter; `createFinetuneJob` creates linked embedding row (best-effort); gRPC `CompleteTask` hook calls
  `UpdateEmbeddingJobOutcome` (best-effort) using parsed `FinetuneTaskOutput`; orchestrator wires `PostgresEmbeddingJobStore`
  for both HTTP handler and gRPC server. Web: OpenAPI `EmbeddingJob` schema + `/embedding-jobs` paths; regenerated `api-types.ts`;
  `EmbeddingJob` type alias; `fetchEmbeddingJobs`/`fetchEmbeddingJob` in `api.ts`; BFF routes `app/api/embedding-jobs/`;
  `EmbeddingJobTable` component (query key `embedding-jobs`, staleTime 30s, metrics parsed from JSONB); `/embeddings` page; nav link.
  4 new Go handler tests; 4 new web component tests.

- **M9b: Production failure miner.**
  Migration `202606160001_finetune_jobs.sql` adds `finetune_jobs` table (run_id FK, status, metrics,
  outcome). Go: `internal/store/finetune.go` (`FinetuneJobStore` interface + `PostgresFinetuneJobStore`);
  HTTP routes `POST /api/v1/finetune-jobs`, `GET /api/v1/finetune-jobs`, `GET /api/v1/finetune-jobs/{job_id}`;
  gRPC `CompleteTask` hook calls `FinalizeFinetuneJob` (best-effort) when a finetune_job task finishes.
  Python: `_run_finetune_job()` in `worker/helix/worker/__main__.py` runs mine→train→promote using temp
  SQLiteStore; `handle_finetune_job` registered as `"finetune_job"` workflow; `mine_from_clickhouse`
  redesigned to mine all ClickHouse traces without requiring a prior eval run.
  Web: BFF routes `web/app/api/finetune-jobs/`, `FinetuneJobTable` component, `/finetune-jobs` page,
  nav link. OpenAPI schema updated with `FinetuneJob` + `CreateFinetuneJobRequest`.
  3 new Python worker tests; 7 new Go handler tests; 4 new web component tests.
  Integration: `worker/tests/integration/test_finetune.py` (HELIX_INTEGRATION-gated) exercises the
  full POST → NATS → worker → gRPC → Postgres path against a live orchestrator + a worker on the
  `finetune_job` pool: create/get/list contract, terminal-state poll, missing-split 400, auth 401.

- **M9a: Integration test suite.**
  Go: `internal/clickhouse/integration_test.go` (`//go:build integration`) — 6 tests covering
  all four writer/reader pairs (RetrievalWriter round-trip, LlmCallWriter round-trip,
  EvalWriter round-trip with ListEvals + GetEval, BatchWriter + SpanReader round-trip) plus two
  empty-run sentinel checks. Connects to a real ClickHouse via `CLICKHOUSE_URL` env var, calls
  `ch.Open()` + `ch.RunDDL()`, uses `Stop()` to flush async writers before reading.
  Python: `worker/tests/integration/test_clickhouse.py` — 2 async tests for `mine_from_clickhouse`
  against a real ClickHouse seeded via HTTP INSERT; exercises the failure-detection and
  no-failure paths end-to-end. `make test-integration` now runs both Python + Go integration
  tests. Plan doc `docs/m9b-plan.md` added for the production failure miner (M9b).

- **M8: LLM calls fan-out + cost dashboard.**
  Python: `_provider_from_model()` derives provider string from model name prefix;
  `_emit_llm_call_otel()` dual-writes a lightweight OTel span after each `llm_call` SpanLogger
  span closes (no-op when OTel is unconfigured); `current_eval_run_id` contextvar propagated to
  span attrs. 7 new Python tests (`test_llm_call_otel.py`).
  Go: `internal/clickhouse/llm_call_writer.go` — `LlmCallWriter` (async buffered-channel, channel
  size 1000, 200ms ticker, maxBatch 500); `llm_call_reader.go` — `LlmCallReader.ListLlmCalls`
  (500-row limit, optional `run_id` filter). `internal/otlp/server.go` gains `llmCallSink`
  interface, `WithLlmCalls()` setter, fan-out in `Export()` (gates on
  `name=="llm_call" && kind=="llm"`), and `parseLlmCallRow()`.
  `internal/api/handler.go` gains `llmCallQuerier` interface, `WithLlmCalls()` setter,
  `GET /api/v1/llm-calls` handler (503 on nil reader, `?run_id=` filter).
  `cmd/collector/main.go` wires `LlmCallWriter` + `.WithLlmCalls(lcw)`.
  `cmd/orchestrator/main.go` wires `LlmCallReader` + `h.WithLlmCalls(lcr)`.
  Web: `openapi.yaml` adds `LlmCallRow` schema + `/llm-calls` path; BFF route
  `web/app/api/llm-calls/route.ts`; `LlmCallTable` client component; `/llm-calls` page;
  "LLM Calls" nav link; "View LLM calls →" link from eval detail; 4 new web tests.

- **M7: Retrievals fan-out + ClickHouse miner path + retrieval view.**
  Python: `current_eval_run_id` contextvar propagated from `evaluate()` to the retriever;
  `_emit_retrieval_otel()` dual-writes a lightweight OTel span for each `retrieve` call after
  the `SpanLogger` span closes (no-op when `OTEL_EXPORTER_OTLP_ENDPOINT` unset).
  `mine_from_clickhouse()` queries ClickHouse HTTP API (`CLICKHOUSE_HTTP_URL`) for workflow
  and retrieval spans, builds synthetic span dicts, and routes through the existing
  `mine_failures()` — no new deps (uses existing `httpx`). `_finetune` in `cli.py`
  routes to `mine_from_clickhouse` when `CLICKHOUSE_HTTP_URL` is set, else falls back to JSONL.
  7 new Python tests (`test_retriever_otel.py` × 3, `test_miner_clickhouse.py` × 4).
  Go: `internal/clickhouse/retrieval_writer.go` — `RetrievalWriter` (async buffered-channel,
  same pattern as `BatchWriter`), exported `ResultTuple`; `retrieval_reader.go` —
  `RetrievalReader.ListRetrievals` (parameterized vs. global, 500-row limit).
  `internal/otlp/server.go` gains `retrievalSink` interface, `NewServerWithRetrieval` constructor,
  fan-out logic in `Export` (gates on `name=="retrieve" && kind=="retrieval"`), and
  `parseRetrievalRow` (JSON results → `[]ResultTuple`, duration from nano timestamps).
  `internal/api/handler.go` gains `retrievalQuerier` interface, `WithRetrievals` setter,
  `GET /api/v1/retrievals` handler (503 on nil reader, `?run_id=` filter).
  `cmd/collector/main.go` wires `RetrievalWriter` + `NewServerWithRetrieval`.
  `cmd/orchestrator/main.go` wires `WithRetrievals`. 8 new Go tests.
  Dashboard: `/retrievals` page with `<RetrievalTable>` (query, retriever, top-k, recall@k,
  run ID, timestamp, duration; `staleTime: Infinity`, 503-tolerant error UX).
  BFF route `web/app/api/retrievals/route.ts` proxies `GET /api/v1/retrievals?run_id=…`.
  `eval-detail.tsx` gains "View retrievals →" link. Nav updated. `web/openapi.yaml`
  extended with `RetrievalRow` schema and `/retrievals` path; types regenerated.
  4 new vitest tests.

- **M6: Eval views slice landed.**
  Go: `POST /api/v1/evals/{eval_id}/events` persists per-example scores to ClickHouse
  synchronously (overrides connection-level `async_insert=1` with per-query `async_insert=0`);
  `GET /api/v1/evals` returns summaries (example count, scorer means); `GET /api/v1/evals/{eval_id}`
  returns per-example events. All three return 503 when ClickHouse is unset.
  New packages: `internal/clickhouse/eval_writer.go`, `internal/clickhouse/eval_reader.go`;
  handler gains `WithEvals(w, r)` setter; 11 new Go handler tests + 5 writer unit tests.
  Python: `helix/eval/reporter.py` adds `EvalReporter` Protocol + `OrchestratorEvalReporter`
  (best-effort POST, swallows `httpx.HTTPError`; `default_reporter()` factory reads env vars);
  `evaluate()` in `harness.py` gains `reporter` param; `cli.py` wires `default_reporter()`.
  7 new reporter tests + 2 harness reporter tests.
  Dashboard: `/evals` list page (`<EvalTable>` — dynamic scorer columns, 10 s refetch, 503 UX)
  and `/evals/[id]` detail page (`<EvalDetail>` — metric cards + per-example score table,
  green/red pass/fail coloring). BFF routes `web/app/api/evals/**` proxy with bearer token.
  Nav updated. `web/openapi.yaml` extended with `EvalSummary`, `EvalEvent`, `ScorerMean`,
  `RecordEvalEventsRequest` schemas; types regenerated. 7 new vitest tests.

- **M5: Trace endpoint + dashboard trace view + CI wiring.**
  Go: `GET /api/v1/runs/{run_id}/trace` reads spans from ClickHouse by `trace_id`
  and rewrites `s3://` blob attributes to presigned MinIO HTTPS URLs (1h expiry).
  Returns 503 with a clear message when `CLICKHOUSE_URL` is unset — no config required
  for running without ClickHouse. New packages: `internal/clickhouse/reader.go`,
  `internal/minio/presigner.go` (new dep: `minio/minio-go/v7`); handler gains
  `WithTrace(sr, presigner)` setter; `config.ClickHouseURL` optional field; 5 new
  Go handler tests + 7 presigner unit tests.
  Dashboard: `/runs/[id]/trace` page with `<SpanTree>` — collapsible parent-child
  tree built from `parent_span_id`; per-span attribute table; `_url` attributes show a
  lazy "Load payload" button (direct fetch of presigned URL, no BFF needed). "View trace"
  button added to run-detail. BFF route `web/app/api/runs/[id]/trace/route.ts` proxies
  with bearer token. 8 vitest tests. `web-gate` wired into root `make test` + `make lint`.

- **M4: Dashboard (thin Runs slice) landed.**
  New `web/` Next.js 14 (App Router) app: `/runs` (table + status filter + 3 s polling) and
  `/runs/[id]` (metadata, input/output JSON, task tree, cancel). Data flows through a
  server-side BFF proxy (`web/app/api/runs/**`) that attaches the bearer token, so it never
  reaches the browser and the orchestrator needs no CORS. TanStack Query + shadcn/ui +
  Tailwind; types generated from `web/openapi.yaml` via `openapi-typescript`. Backend change
  is additive: `store.ListTasksForRun` + `GET /api/v1/runs/{id}` now returns a `tasks` array.
  18 vitest tests + 3 new Go handler tests; `web` kept out of the root gate (run `make web-gate`).

- **M3: Redis + MinIO milestone landed.**
  Redis 7 and MinIO added to `docker-compose.yml` (MinIO API remapped to host 9100 to avoid
  ClickHouse's 9000). Redis: an exactly-once sentinel keyed on `(task_id, attempt)` wired into
  `RemoteEngine` (`worker/helix/runtime/idempotency.py`), the public `helix.exactly_once(...)`
  helper, and a distributed token-bucket LLM rate limiter (`worker/helix/tools/rate_limit.py`).
  MinIO: a `BlobStore` (`worker/helix/tools/blob.py`) implementing the
  `s3://helix-blobs/<y>/<m>/<d>/<span_id>.bin` scheme with bucket bootstrap, presigned URLs,
  and a `maybe_offload` helper that pushes >32 KB span payloads (`prompt_uri`/`completion_uri`)
  off-span — wired into the LLM adapter behind `HELIX_SPAN_PAYLOADS` (default off). All three are
  no-ops when `REDIS_URL`/`S3_ENDPOINT` are unset; `make eval` and determinism are unchanged.
  `make dev` now boots Redis + MinIO; new unit tests for the sentinel, blob store, and limiter.
  Made the `redis` import lazy across worker modules so `import helix` stays free of redis's
  transitive OpenTelemetry pull (see ISSUES.md); hardened `test_otel.py` accordingly.

- **M2: ClickHouse + OTel collector milestone landed.**
  ClickHouse 24 added to `docker-compose.yml`. Schema in `migrations/clickhouse/202606150001_initial_schema.sql`
  (`spans` with 90-day TTL + async inserts; shell tables `llm_calls`, `retrievals`, `eval_events` for M5).
  New Go binary `cmd/collector/`: OTLP/gRPC receiver → `internal/clickhouse.BatchWriter` (200 ms flush,
  500-row batches). New `worker/helix/otel.py`: `OtelSpanExporter` + `configure_otel()` — no-op when
  `OTEL_EXPORTER_OTLP_ENDPOINT` unset, dual-write alongside JSONL when set.
  `make build` now produces `bin/orchestrator` **and** `bin/collector`. `make collector` runs the collector.
  Unit tests: `internal/clickhouse/writer_test.go` (DDL + buffer), `internal/otlp/server_test.go`
  (proto translation), `worker/tests/test_otel.py` (no-op + configure path).

- **M1: Go orchestrator milestone landed.**
  Proto contracts (`proto/helix/v1/`), Postgres schema (`migrations/202606150001_initial_schema.sql`),
  Go orchestrator binary (`cmd/orchestrator/`) with gRPC (RegisterWorker, Heartbeat, CompleteTask, Checkpoint)
  and REST (`/api/v1/runs`), NATS JetStream dispatch, Python `RemoteEngine`
  (`worker/helix/runtime/remote_engine.py`), and worker entrypoint (`python -m helix.worker`).
  `make eval` continues unchanged in local mode. `make test-integration` exercises the full stack.
  `make dev` now boots Qdrant + Postgres + NATS.

- **BRIGHT multi-seed replication (B4 seed=1, B5 seed=2): lift reproduces across all seeds.**
  B4: 0.2528 → 0.3436 (Δ +0.0908), promoted. B5: 0.2528 → 0.3433 (Δ +0.0905), promoted.
  Cross-seed delta spread: 0.003 pp. Paired 95% CIs all exclude zero (P(Δ≤0) ≤ 0.013).
  Improvements dominate regressions ~15:5 in every run. Training randomness has no meaningful
  effect on the outcome. Artifacts: `evals/baselines/bright_b{4,5}_canary_flips.json`.

- **BRIGHT-B3 hardened: paired significance test confirms the +0.0886 lift is real.**
  New `scripts/analyze_canary_flips.py` re-runs the canary's exact hybrid retrieval per question
  and computes a paired test the canary omitted. Reconciles to 0.2528 → 0.3413 and adds:
  paired bootstrap 95% CI [+0.0111, +0.1716] (excludes 0), bootstrap P(Δ≤0)=0.012, sign-test
  p=0.041; 15 improved / 5 regressed / 31 unchanged (7 Miss→Hit vs 3 Hit→Miss). Improvements
  dominate regressions 15:5 — inverse of the net-negative HotpotQA pattern. Result artifact:
  `evals/baselines/bright_b3_canary_flips.json`.

- **BRIGHT-B3: thesis confirmed. Fine-tune lifts recall@10 by +8.86 pp on hard held-out data.**
  First valid BRIGHT biology canary measurement (stratified 52/51 split, fixed dispatch bug).
  92 failures mined from 52 training questions → 92 triplets → 3-epoch fine-tune (loss 0.7066).
  Canary recall@10: 0.2528 → 0.3413 (Δ +0.0886) → promoted to `corpus.bright.active`.
  35% relative improvement over base; 51 held-out questions with 0% training-set overlap.

- **Fixed critical canary dispatch bug (ACTIVE_ALIAS hardcode → Δ=0 on BRIGHT).**
  `_build_promotion_backends._retrieve()` in `helix/cli.py` compared `collection == ACTIVE_ALIAS`
  (hardcoded `"corpus.active"`). When `--promotion-alias corpus.bright.active`, neither the
  before-arm nor the after-arm matched, so both routed to the candidate retriever → Δ=0 by
  construction. BRIGHT-B1 and B2 were both corrupted by this bug. Fix: dispatch on
  `collection == candidate_collection` instead. Commit `d410252`. Logged in ISSUES.md.

- **BRIGHT biology stratified split (52 train / 51 canary, interleaved by base recall).**
  Replaced the random 80/23 B1 split (mean recall: train=0.1640, canary=0.5815 — skewed) with
  a stratified interleaved split: mean recall train=0.2615, canary=0.2528 (within 0.009 pp).

- **BRIGHT biology mini-experiment: base recall@10 = 0.2572 (headroom confirmed).**
  Indexed 10,372-doc corpus (372 gold + 10k sampled distractors), measured
  HybridRetriever recall@10 on all 103 biology queries. Full hits: 7, partial: 46,
  misses: 50. Dramatic contrast with HotpotQA (0.94): BRIGHT provides the headroom
  needed to validate the fine-tune thesis. Fine-tune run initiated.

- **`finetune` CLI parameterised for arbitrary base collection + promotion alias.**
  Added `--collection` (base arm for mining + canary before-arm) and `--promotion-alias`
  (alias to swap on promotion). Default is `corpus.active` for backward compat.
  `promote_candidate()` gains `active_alias` kwarg (same default). Enables BRIGHT
  experiment without touching the HotpotQA corpus or `corpus.active` alias.

- **BRIGHT biology data pipeline added.**
  `scripts/prepare_bright.py`: downloads xlangai/BRIGHT biology, produces
  `data/bright_corpus.jsonl` (gold + sampled distractors) and
  `evals/datasets/bright_biology_dev.jsonl` (103 queries in Helix eval format).
  `scripts/check_bright_recall.py`: direct HybridRetriever recall check (no LLM calls).
  Makefile: `seed-bright`, `check-bright`, `finetune-bright` targets.
  Splits: `bright_biology_train.jsonl` (80 q, mining) + `bright_biology_canary.jsonl` (23 q).

- **Per-question flip analysis for run 4 (fine-tune regression mechanism documented).**
  Full HybridRetriever comparison of base vs run-4 fine-tuned embedder on all 100 dev
  questions: 82 no-change, 6 hit→miss, 3 miss→hit, 9 both-miss. All 6 regressions follow
  the same pattern: recall 1.00→0.50 on 2-hop questions — the fine-tuned model finds one
  gold doc but drops the second. Mechanism documented in `docs/vertical-slice-plan.md`.

- **`make lint` fixed: now works without venv activated.**
  - `Makefile`: use `PYTHONPATH=worker python3.12` for holdout integrity check, `python3.12 -m mypy`
    for type-checking. No longer requires the active venv for these targets.
  - `scripts/check_holdout_integrity.py`: made standalone (no helix import, no transitive deps).
    Added to CI guard allowlist in `.github/workflows/holdout-guard.yml`.
  - `worker/pyproject.toml`: extended mypy `ignore_missing_imports` to cover `aiosqlite`,
    `qdrant_client`, `numpy`, `torch`, `safetensors`, `click`; added `disallow_untyped_decorators
    = false` override for `helix.cli`. Removes false positives when type-checking outside venv.
  - `worker/helix/rag/trainer/train.py`: removed now-redundant `# type: ignore[arg-type]` on
    `DataLoader` call (becomes unused when torch is in `ignore_missing_imports`).

- **Experimental findings written up in `docs/vertical-slice-plan.md`.**
  New section "Experimental results (M0 slice)" documents: authoritative baseline, all 4 run
  results, ceiling-effect analysis (0.94 base recall → no headroom), bottleneck diagnosis
  (LLM sub-question decomposition loses 0.29 recall, not the retriever), per-question flip
  breakdown, and path forward (BRIGHT corpus).

- **Fine-tune lift on the HotpotQA dev set is not statistically detectable (3-run summary).**
  After fixing the corpus mismatch (run 2) and the stale-alias bug (run 4 — the first
  fully valid before/after), the canary recall@10 deltas across all completed runs are:
  - Run 1 (train 150, confounded corpus): 291 triplets, 0.960 → 0.935, Δ −0.025
  - Run 2 (train 150): 19 triplets, 0.940 → 0.950, Δ +0.010 (promoted, then rolled back)
  - Run 4 (train 400, clean): 62 triplets, 0.940 → 0.925, Δ −0.015 (archived)
  All three deltas fall inside heavily overlapping 95% CIs (e.g. run 4: before [0.905, 0.970]
  vs after [0.885, 0.960]). **No run shows a statistically significant effect in either
  direction.** Root cause: the base retriever already scores 0.94–0.96 recall@10 on the dev
  set — there is essentially no headroom for mined-failure fine-tuning to demonstrate a
  measurable lift. Run 2's "promotion" was within noise (a coin-flip), not a real improvement.
  The thesis (mined-failure fine-tuning beats a strong baseline) needs a canary with actual
  headroom to be testable — likely the harder target-state corpus (BRIGHT), not HotpotQA.
  `corpus.active` left on `corpus.base` (run 2's noise-level promotion was reverted).

- **400-question train split runs to completion; 1000-question split does not.**
  `hotpotqa_train_1000.jsonl` mining was killed at ~4.5 h (container session ceiling) with
  zero failure_cases saved — `evaluate()` commits all-or-nothing at the end of the run. The
  400-question split (qs 1–150 warm in LLM cache, 151–400 cold) mines in ~1 h and produced
  62 failures. See ISSUES.md for the incremental-persistence follow-up.

- **First promoted fine-tune run (run 2) — clean apples-to-apples result.**
  Re-ran `helix.cli finetune` after rebuilding `corpus.base` from the full 15 568-chunk corpus
  so both arms searched identical-size indices. Results:
  - Mining: 19/150 train questions failed direct retrieval (vs 142/150 in run 1 — the larger
    corpus covers more training questions). 19 failure cases → 19 contrastive triplets.
  - Training: 3 epochs, train_loss=1.53 (92 s; fewer examples than run 1).
  - Canary eval: before recall@10 = 0.9400, after recall@10 = 0.9500, Δ = **+0.0100**.
  - Decision: **promoted**. `corpus.active` alias now points to the fine-tuned candidate
    collection (`b72904285aef4680b447728cbfb2ec05`).
  - Note: direct-retrieval recall (0.94/0.95) remains much higher than end-to-end eval recall
    (0.6500); the bottleneck is LLM sub-question decomposition, not the retriever.

- **New baseline on full 15 512-doc corpus** (`evals/baselines/hotpotqa_dev_100_baseline.json`).
  After rebuilding `corpus.base` from the complete 15 568-chunk index, re-ran the 100-question
  dev eval: `retrieval_recall@10 = 0.6500 [0.6050, 0.6950]`, `answer_f1 = 0.1492 [0.1277,
  0.1734]`, `citation_precision = 0.8915 [0.8475, 0.9357]`. The slight recall drop from the
  prior estimate (~0.69) is expected — the larger corpus introduces more distractors for
  the same set of gold documents. This is now the authoritative baseline for the fine-tune
  comparison.

- **Fix: cache `_tiktoken_counter()` result after first call** (`helix/rag/chunker.py`). With
  `token_counter=None` (the CLI default), every `chunk_document` call previously retried the
  tiktoken `cl100k_base` blob download, adding ~10 min of failing HTTP round-trips before
  embedding started on a 15 K-doc corpus. A module-level sentinel list now stores the resolved
  counter (tiktoken or heuristic fallback) after the first call; subsequent calls are O(1).
  139 tests, mypy --strict clean, no change to chunk counts.

- **First real end-to-end fine-tune measurement on the full corpus.**
  Ran `make finetune` (via `helix.cli finetune`) on `hotpotqa_train_150.jsonl` against the
  full 15 512-doc corpus and `hotpotqa_dev_100.jsonl`. Results:
  - Mining: 142/150 questions failed direct retrieval (recall@10 = 0.027 on train); 291 failure
    cases → 291 contrastive triplets.
  - Training: 3 epochs, batch_size=4, loss=0.336; checkpoint saved to
    `data/models/ae7289f02f69439080e17fd85babe9ae/`.
  - Canary eval: before recall@10 = 0.960 [CI 0.930–0.985] (base hybrid retriever, old
    5 937-point corpus); after recall@10 = 0.935 [CI 0.900–0.965] (fine-tuned hybrid retriever,
    new 15 568-point corpus); delta = −0.025.
  - Decision: **archived** (negative delta).
  - Important caveat: before and after arms searched indices of different sizes (5 937 vs
    15 568 chunks), confounding the delta. Next step: rebuild `corpus.base` with the full
    corpus before the next finetune run (see ISSUES.md "Corpus base index stale").

- **Fix the fine-tuned checkpoint save/reload round-trip.** The Nomic Embed v1.5 remote
  modeling code's `save_pretrained` writes transformer weights under a doubled
  `encoder.encoder.layers.*` prefix while reload expects `encoder.layers.*`, so a reloaded
  checkpoint silently dropped all 108 fine-tuned transformer tensors and fell back to base
  weights — making every promotion canary evaluate a no-op "candidate" (reproduced even on an
  untrained base model: save→reload perturbed embeddings by max-abs 3.29). `_default_train_fn`
  now calls `_normalize_nomic_checkpoint()` after `model.save()` to de-double the prefix in the
  saved `*.safetensors`; the fix is idempotent and self-limiting (a future fixed library leaves
  canonical checkpoints untouched). After the fix, save→reload embeddings match the in-memory
  model exactly (max-abs 0.0). 2 new trainer tests. Surfaced by the first real end-to-end run.
- Declare `accelerate>=1.1.0` in `worker/pyproject.toml`. `sentence-transformers` `.fit()`
  delegates to `transformers.Trainer`, which hard-requires `accelerate` even for single-device
  CPU training; without it the real fine-tune raised `ImportError` at the `train_embedding` step.
  Surfaced by the first real end-to-end `finetune` run (the mining-eval resilience fix let the
  job advance past mining into training, where the missing dep was hit). `docs/tech-stack.md`
  updated to note the pin.
- **Mining-eval resilience** (`633f24a`): `evaluate()` gains a `tolerate_failures=True` parameter
  that skips per-example failures (after all retries) instead of aborting the run. Skipped count
  is recorded in `EvalReport.examples_skipped`, propagated into `FinetuneResult.failures_skipped`,
  and printed by `make finetune` when > 0. `_finetune()` passes `tolerate_failures=True` for the
  mining eval; baseline `eval` command remains all-or-nothing. Three new harness tests (partial
  skips, all-fail, default-raises) + one CLI test. 136 total tests, mypy --strict clean.
- Make the promotion canary run the **full hybrid pipeline** (dense + BM25 + rerank) instead of
  dense-only retrieval, so the promote/archive decision reflects end-to-end recall: a candidate
  whose dense gain is washed out by the reranker is no longer promoted. The CLI's
  `_build_promotion_backends` now builds two `HybridRetriever`s sharing one BM25 index + reranker,
  differing only in the dense embedder and its target collection (base model over `corpus.active`,
  the fine-tuned checkpoint over `corpus.candidate.<job_id>`); doc-ids are deduped order-preserving
  to match how the workflow builds `retrieved_doc_ids`. Adds `QdrantAdapter.for_collection()` (a
  sibling adapter scoped to another collection over the same client) and a `_build_candidate_embedder`
  CLI seam. New integration test drives the real hybrid retrieve_fn over embedded Qdrant + BM25.
  132 total tests, mypy --strict clean.
- Add the `finetune` CLI command + `make finetune` (Phase 4): orchestrates the full
  mine → train → promote loop end-to-end against one `embedding_jobs` row.
  `python -m helix.cli finetune --train <split> --eval <split> --corpus <path>` evaluates the
  train split through the current pipeline (persisting results + spans), mines retrieval failures,
  builds contrastive triplets, fine-tunes the embedder, then canary-evaluates the candidate on the
  dev split and swaps `corpus.active` only on a positive recall@10 lift (otherwise archives).
  Heavy backends are injected via new CLI factory seams (`_build_store`, `_train_backend`,
  `_build_promotion_backends`) so the loop is unit-tested without a model or Qdrant server. Adds a
  `FinetuneResult` summary (status, failures mined, triplets built, before/after metrics) and a
  "Fine-tune loop (slice extension)" section to `docs/vertical-slice-plan.md`. 2 new CLI tests
  (full loop + no-failures archive); 131 total tests, mypy --strict clean on 35 files. (Phase 4)
- Add the promotion + canary-eval phase (Phase 3): `helix/rag/promotion/promote.py` —
  `promote_candidate()` re-indexes the full corpus with the candidate checkpoint into
  `corpus.candidate.<job_id>`, measures retrieval_recall@10 before (current `corpus.active`,
  baseline embedder) and after (candidate embedder, new collection) with 95% bootstrap CIs,
  then atomically swaps `corpus.active` to the candidate via `set_alias` only when
  `after.mean > before.mean`; otherwise archives. The job record in `embedding_jobs` is updated
  to `promoted` or `archived` with full CI metrics and `artifact_uri` regardless of outcome.
  Adds `upsert_to()` and `search_in()` to `QdrantAdapter` for explicit-collection access that
  bypasses the alias during indexing and retrieval. Both heavy operations (`index_fn`,
  `retrieve_fn`) are injectable so 12 new tests run without a model or Qdrant instance.
  129 total tests, mypy --strict clean on 35 files. (Phase 3)
- Add the embedding trainer (Phase 2): `helix/rag/trainer/` — `triplets.py` turns mined
  `FailureCase` records into prefixed `(query, gold_passage, hard_negatives)` contrastive
  triplets (Nomic `search_query:`/`search_document:` prefixes applied here, reused from
  `embedder.py`), dropping cases with no gold text or no resolvable hard negative. `train.py`
  fine-tunes Nomic Embed v1.5 with `MultipleNegativesRankingLoss` (InfoNCE) and saves the
  candidate checkpoint; the training backend is injectable (`train_fn`) so tests run without the
  0.5 GB model, and the default backend seeds torch/numpy/python RNGs for reproducible candidates.
  Adds an `embedding_jobs` SQLite table (`create/update/get_embedding_job`, status lifecycle with
  auto `promoted_at`) mirroring `data-model.md`. 12 new tests; 114 total, mypy --strict clean. (Phase 2)
- Add the failure miner (Phase 1): `helix/rag/miner/` — a four-signature rule classifier
  (`lexical_only`, `semantic_mismatch`, `multi_hop_miss`, `ambiguous`) in `signatures.py`, and
  `mine_failures` in `miner.py` which joins `data/spans.jsonl` retrieval spans to per-example
  eval results, identifies missed gold passages (recall < 1.0), classifies each failure, and
  returns `FailureCase` records carrying the representative query, missed gold doc, text, ranked
  retrieved set, and up to `max_hard_negatives` retrieved-but-wrong doc_ids for the trainer.
  Adds a `failure_cases` SQLite table to `sqlite_store.py` with idempotent `save_failure_cases`
  / `get_failure_cases` (filter by signature). Adds `load_corpus` to `helix/eval/corpus.py`.
  14 new unit tests; all 102 tests pass, mypy --strict clean on 30 files. (Phase 1)
- Seed a mining/train split for the embedding fine-tune loop (Phase 0): `scripts/prepare_train_split.py`
  writes `evals/datasets/hotpotqa_train_1000.jsonl` (HotpotQA distractor questions 600-1600), disjoint
  from the dev set (0-100) and the sequestered holdout (100-600). Failures mined from this split train
  the embedding model while `hotpotqa_dev_100` stays a fair held-out set for measuring recall@10 lift.
  `scripts/prepare_corpus.py` now indexes the first 1600 questions (was 600) so the corpus covers all
  three splits — referential integrity verified for dev/holdout/train (corpus grew 5911 → 15512 docs).
- Make the eval harness resilient to per-example failures: `evaluate` now retries each
  example up to `max_attempts` (default 3) with exponential backoff, so a transient provider
  error on one question no longer aborts the whole batch. The backoff sleeps outside the
  concurrency semaphore, and because workflow LLM calls are cached, a retried example reuses
  the sub-calls that already succeeded and only re-issues the failed one.
- Enable LiteLLM's provider retries in the LLM adapter: pass `num_retries` (default 4,
  override via `HELIX_LLM_NUM_RETRIES`) to `acompletion` so transient provider errors
  (503/429/timeouts) are retried with exponential backoff instead of aborting a 100-question
  eval on the first blip. The adapter still implements no retry loop of its own — LiteLLM owns
  the backoff, consistent with the cache/metering/replay design. `num_retries` is not part of
  the cache key (it does not affect output).
- Pin `einops` in the worker dependencies: the Nomic Embed v1.5 remote modeling code
  imports it, so a clean checkout failed at the first `embed_documents` without it.
- Make the chunker's token counter resilient: `cl100k_base` lives on a blob store that
  is unreachable in network-restricted environments (403), which previously failed the
  entire `index`. `_tiktoken_counter` now degrades to a deterministic char-based heuristic
  (with a `RuntimeWarning`) when the tokenizer can't be fetched. Behavior is unchanged when
  tiktoken is reachable; for the HotpotQA corpus the impact is negligible (99.8% of docs are
  under the chunk budget, so chunk boundaries are essentially identical either way).
- Scaffold the vertical-slice worker package: root `Makefile`, `worker/pyproject.toml`
  (pinned deps + ruff/mypy/pytest config), the `helix/` package tree with empty
  `__init__.py` files, a `.gitignore` for `data/`/`*.db`, and a smoke test. `make lint`
  and `make test` pass on the empty package. (Task 1)
- Add the SDK authoring surface for local execution: `@helix.task`, `@helix.workflow`
  (with `.local()`), and `helix.gather`, plus the `Doc`/`Citation`/`Answer` core types.
  Decorators record retry/timeout metadata (inert locally) and keep a single dispatch
  point for the engine to slot into later. (Task 2)
- Add `helix.logging`: a structured span logger writing JSONL to `data/spans.jsonl`
  with a `SpanLogger.span()` context manager and a `trace()` binder. The span stack and
  per-run `trace_id` propagate via `contextvars`, so nested spans get correct
  `parent_span_id` across `await`/`gather`. Field names match the target ClickHouse
  `spans` schema. (Task 3)
- Add `helix.runtime.sqlite_store.SqliteStore`: async CRUD over the slice's SQLite state
  (`runs`, `tasks`, `eval_results`, `datasets`) with `create_run`/`update_run`,
  `create_task`/`update_task`, `store_eval_result`/`get_eval_results`, and an idempotent
  `register_dataset`. Single connection, serialized writes; JSON state in TEXT columns. (Task 4)
- Add the asyncio engine (`helix.runtime.engine.Engine`): runs a submitted workflow as a
  coroutine and dispatches each `@task` call through an `asyncio.Queue`, returning a `Future`.
  Mode is detected via a `contextvars.ContextVar[Engine | None]` (new `helix.runtime.context`),
  so workflow code is identical in `.local()` and `submit()`. Persists run/task lifecycle to
  SQLite, emits a `kind="task"` span per dispatch, and retries once before failing. Also adds
  `SqliteStore.get_tasks`. Corrected the slice-plan span-kind contract from `workflow` to
  `task`. (Task 5)
- Add the LiteLLM tool adapter (`helix.tools.litellm_adapter.llm_call`) and disk-backed
  response cache (`helix.tools.llm_cache.LLMCache`). Async wrapper over `acompletion` that
  emits a `kind="llm"` span (model, token counts, `cost_usd`, `cache_hit`, `replayed`),
  defaults `temperature=0`, and caches by `sha256` of canonical generation params. Cache hits
  replay with `cost_usd=0`/`replayed=true`; on by default outside production, off via
  `HELIX_LLM_CACHE=0`. LiteLLM is lazily imported and injectable for testing. (Task 6)
- Add the embedding client (`helix.tools.embedder.Embedder`): Nomic Embed v1.5 via
  sentence-transformers, with `embed_queries`/`embed_documents` applying the `search_query:` /
  `search_document:` task prefixes, internal batching (default 64), and a `kind="internal"`
  span (`model`, `count`, `dimension`). The model is lazily loaded and the encode fn is
  injectable, so tests run against a stub. (Task 7)
- Add the Qdrant adapter (`helix.tools.qdrant_adapter.QdrantAdapter`): async `upsert` (batched,
  100), `search` (via `query_points`), `create_collection`, and `set_alias`. All reads/writes go
  through a collection alias (default `corpus.active`); `search` emits a `kind="retrieval"` span.
  Client is lazily imported and injectable, so tests run against Qdrant's in-memory local mode.
  Bumped the `qdrant-client` floor to `>=1.12` for the `query_points` API. (Task 8)
- Add the document chunker (`helix.rag.chunker.chunk_document`): structural splitting
  (paragraphs → sentences → word-window fallback), greedy packing to `max_tokens` (default 512)
  with `overlap_tokens` (default 64) carried across boundaries, deterministic `{doc_id}#chunk{N}`
  ids, and `tiktoken` (`cl100k_base`) sizing. The token counter is injectable for testing. Adds
  `tiktoken` as a dependency. (Task 9)
- Add the indexer (`helix.rag.indexer.index_corpus`): loads a JSONL corpus, chunks every doc,
  embeds all chunks, and upserts them into Qdrant with `{doc_id, chunk_id, source, text}`
  payloads, pointing the `corpus.active` alias at the new collection. Chunk ids map to
  deterministic `uuid5` point ids (re-index overwrites). Returns an `IndexResult` summary and
  wraps the run in a `kind="internal"` span. (Task 10)
- Add BM25 sparse retrieval (`helix.tools.bm25.BM25Index`): builds an in-memory
  `rank_bm25.BM25Okapi` index over chunks (lowercase whitespace tokenization), `search` returns
  ranked `ScoredChunk`s, and `save`/`load` pickle the index for reuse. Empty corpus yields no
  results. (Task 11)
- Add the hybrid retriever (`helix.rag.retriever.HybridRetriever`) and BGE reranker
  (`helix.tools.reranker.Reranker`): dense (Qdrant) + sparse (BM25) candidates fused by RRF
  (`k=60`), reranked by a cross-encoder, returned as top-k `Doc`s carrying
  `metadata["doc_id"]` for the recall scorer. Emits a `kind="retrieval"` span
  (`query`, `retriever`, `top_k`, `results`). Reranker model is lazily loaded and the predict
  fn injectable for testing. (Task 12)
- Add corpus preparation: `helix.eval.corpus` (pure logic — `wiki_doc_id` hashing, `build_corpus`
  dedup-by-title over both HotpotQA context shapes, `write_corpus` JSONL) plus a thin
  `scripts/prepare_corpus.py` that downloads HotpotQA distractor-dev via `datasets` and writes
  `data/corpus.jsonl`. The `wiki_<title_hash>` id scheme is shared so Task 14's `supporting_facts`
  resolve against the corpus. Adds `datasets` as a dependency. (Task 13)
- Add HotpotQA eval-dataset prep: `helix.eval.hotpotqa` (pure — `build_questions` to the
  `data-model.md` schema over both supporting-fact shapes, `write_examples`, and
  `missing_doc_ids`/`supporting_doc_ids` integrity checks) plus `scripts/prepare_hotpotqa.py`,
  which writes `evals/datasets/hotpotqa_dev_100.jsonl` and validates supporting-fact `doc_id`s
  against `data/corpus.jsonl`. Supporting-fact titles reuse `wiki_doc_id`. (Task 14)
- Add the `deep_research` workflow (`helix.workflows.deep_research`): `decompose` →
  parallel `retrieve` → `synthesize`, as `@helix.task`/`@helix.workflow`. LLM calls run at
  `temperature=0`; the workflow attaches the deduped union of retrieved `doc_id`s to
  `Answer.metadata["retrieved_doc_ids"]`. Dependencies are injected via a `contextvars`
  `ResearchDeps` (`using_research_deps`); system prompts live in `helix/workflows/prompts/`.
  Also changes `HybridRetriever` so `Doc.id` is the corpus `doc_id` (chunk_id stays in
  metadata), so recall and citations key off the doc. (Task 15)
- Add the eval harness (`helix.eval.harness`): `load_dataset` (JSONL + schema validation),
  `evaluate(workflow_fn, dataset, scorers, concurrency, store)` (semaphore-bounded async runs,
  per-scorer SQLite persistence, mean/std/seeded-95%-bootstrap-CI aggregation), and `EvalReport`
  (`.metrics`/`.per_example`/`.to_json`). (Task 16)
- Add the holdout access guard (Task 14b, code): `load_dataset` raises `HoldoutAccessError` for
  any `holdout` path unless `HELIX_HOLDOUT_UNLOCK=1`; the holdout filename lives only in
  `harness.py`. `scripts/prepare_hotpotqa.py` extended to emit the 500-question holdout + a
  `.sha256` lock; `scripts/check_holdout_integrity.py` (run in `make lint`, skips if absent); and
  a `holdout-guard.yml` CI workflow that rejects unauthorized holdout filename references. (Task 14b)
- Add the eval scorers (`helix.eval.scorers`): `answer_f1` (token-level F1 with canonical
  HotpotQA/SQuAD normalization — lowercase, punctuation-split, articles removed),
  `citation_precision` (fraction of cited doc_ids that are gold; vacuous 1.0 when no citations),
  and `retrieval_recall_at_k` (gold doc_ids found in the top-k `retrieved_doc_ids`), plus
  `default_scorers()` keyed for the harness. (Task 17)
- Add the slice CLI (`helix.cli`, `python -m helix.cli`): `index` (chunk + embed a corpus into
  Qdrant and write the BM25 sidecar), `eval` (run `deep_research` over a dataset, score with the
  selected scorers, write the baseline JSON report with bootstrap CIs + model/embedding/timestamp
  metadata), and `run` (answer one question). Heavy components (embedder, Qdrant adapter, reranker,
  LLM completion, token counter) come from monkeypatchable module-level factories so the end-to-end
  CLI test (`tests/test_cli.py`) drives the full pipeline with stubs and on-disk local Qdrant.
  `--no-cache` disables the LLM cache; adds `infra/compose/docker-compose.yml` so `make dev` boots
  Qdrant. This makes `make eval` real. (Task 18)
- Fix the HotpotQA download in `scripts/prepare_corpus.py` and `scripts/prepare_hotpotqa.py`: the
  dataset moved to the `hotpotqa/hotpot_qa` namespace (and to Parquet), so the bare `hotpot_qa` id
  no longer resolves on the Hub. The pure parsers already handle the Parquet `context` /
  `supporting_facts` shapes, so only the dataset id changed.
- Fix corpus coverage in `scripts/prepare_corpus.py`: build from the first 600 questions (not 500)
  so the corpus covers the union of the dev (0–100) and holdout (100–600) splits. Under-covering
  silently failed holdout referential integrity (the holdout's supporting paragraphs were absent).
- Add an embedded Qdrant mode to the CLI (`--qdrant-path` on `index`/`eval`/`run`): runs Qdrant
  on-disk in-process via `AsyncQdrantClient(path=...)`, so the pipeline runs with no Qdrant server
  or Docker daemon. Without it, `--qdrant-url` connects to a server as before. The CLI test now
  exercises the real embedded branch instead of stubbing the adapter.
