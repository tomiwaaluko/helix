# Helix Helm Chart

Production-ready Helm chart for the full Helix stack. Covers all nine
components that are defined in `infra/compose/docker-compose.yml`.

## Components

| Component | Kind | Notes |
|-----------|------|-------|
| orchestrator | Deployment | Go REST + gRPC control plane |
| collector | Deployment | Go OTel/OTLP span ingestion |
| worker (deep_research) | Deployment | Python deep_research pool |
| worker (finetune_job) | Deployment | Python finetune-job pool |
| postgresql | StatefulSet | Run/task/embedding state |
| nats | StatefulSet | JetStream task dispatch |
| clickhouse | StatefulSet | Spans, retrievals, LLM calls |
| redis | Deployment | Exactly-once sentinel + rate limiter |
| minio | StatefulSet | Large span-payload blobs |
| qdrant | StatefulSet | Vector index |

## Prerequisites

- Kubernetes 1.25+
- Helm 3.10+
- PersistentVolume provisioner available in the cluster (for StatefulSet PVCs)

## Images

The orchestrator, collector and worker default to the `0.2.0` release images. Pushing a Git tag
of the form `vX.Y.Z` publishes image tag `X.Y.Z` through `.github/workflows/images.yml` and
`.github/workflows/worker-image.yml`. The worker image is linux/amd64 only. The workers also
need `worker.data.existingClaim` to start.

## Quick start (dev/local)

```bash
helm install helix infra/helm/helix \
  -n helix \
  --create-namespace \
  --set secrets.apiToken=<your-token>
```

## Production install

`values-prod.yaml` refuses to render while any of these four is empty or still the public dev
default. `openssl rand -hex` output is safe inside the connection URLs:

```bash
helm install helix infra/helm/helix \
  -n helix \
  --create-namespace \
  -f infra/helm/helix/values-prod.yaml \
  --set secrets.apiToken="$(openssl rand -hex 32)" \
  --set secrets.grpcToken="$(openssl rand -hex 32)" \
  --set secrets.postgresPassword="$(openssl rand -hex 24)" \
  --set secrets.minioRootPassword="$(openssl rand -hex 24)"
```

The API token you generate here is in the release Secret (`HELIX_API_TOKEN`). ClickHouse has no
password and Qdrant no API key by default; only the NetworkPolicies protect them.

## First-time setup

After all pods are running:

1. Check pod status:

   ```bash
   kubectl get pods -n helix
   ```

2. Run database migrations (the orchestrator also runs them at startup,
   but you can trigger manually):

   ```bash
   kubectl exec -n helix deploy/helix-orchestrator \
     -- /app/orchestrator migrate
   ```

3. Seed the corpus and build the Qdrant index:

   ```bash
   kubectl exec -n helix deploy/helix-worker \
     -- python -m helix.scripts.seed
   ```

## Security defaults

What the chart enforces out of the box. The `helm-kind` CI job checks each item on a kind
cluster (datastores only, without the application Deployments; see the job comment in
`.github/workflows/helm-lint.yml`).

- **NATS users (S4.2).** `nats.conf` (in the release Secret) defines an `orchestrator` and a
  `worker` user. Anonymous clients are refused. The orchestrator may publish
  `helix.tasks.dispatch.*` and create or update the `HELIX_TASKS` stream; workers may only look
  up the stream, create or bind their durable consumers and ack. Both may subscribe to
  `_INBOX.>` (JetStream API replies and push delivery), so one role can still read replies meant
  for the other. A per-user inbox prefix would close that, but the clients have no URL setting
  for it yet. The monitor port (8222) has no auth; only kubelet probes reach it under the
  NetworkPolicies.
- **Redis requirepass (S4.3).** The password is in `redis.conf` (mounted from the Secret, not on
  the command line) and in `REDIS_URL` (`redis://:<password>@host:6379/0`).
- **Scoped MinIO user (S4.5b).** Pods get `S3_ACCESS_KEY=helix-app`. The
  `<release>-minio-setup` hook Job (post-install and post-upgrade) creates the buckets in
  `minio.buckets`, a `helix-app` policy and the user. The policy allows object get/put and
  listing on those buckets, plus `ListAllMyBuckets` (the worker lists buckets at startup). It
  does not allow creating or deleting buckets, deleting objects, or admin calls. The root
  credentials are used only by the MinIO server and the hook. The hook also installs the
  90-day lifecycle rule on `minio.bucket` (include that bucket in `minio.buckets`). The app
  may tag dated span files in this bucket. The hook preserves existing lifecycle rules.
- **Postgres retention (S5.4a).** Set `orchestrator.retentionEnabled: false` to disable the
  daily cleanup of old checkpoints, published outbox history, and stale workers.
- **Generated passwords.** `secrets.natsOrchestratorPassword`, `natsWorkerPassword`,
  `redisPassword` and `minioAppPassword` default to empty. An empty one is read back from the
  existing release Secret, or generated (32 characters) on first install. GitOps tools that render
  with `helm template` cannot read the Secret back, so every render would rotate the passwords.
  For those, set the passwords explicitly. Allowed characters: `A-Z a-z 0-9 . _ ~ -`, at least 8.
- **Pod security (S4.4).** Every pod runs non-root, with `RuntimeDefault` seccomp, no privilege
  escalation, all capabilities dropped and no service-account token. Every container has a
  read-only root filesystem except ClickHouse, whose entrypoint writes `users.d/` at startup.
  Writable paths are emptyDirs (`/tmp`, Redis `/data`, Qdrant `/qdrant/snapshots`, the Postgres
  socket dir). App pods run as uid 65532; the workers get `HOME=/tmp`. Override with
  `<component>.podSecurityContext` and `<component>.securityContext`.
- **NetworkPolicies (S4.4).** `networkPolicy.enabled` (default true) denies all ingress to
  release pods and then allows each port only from the components that use it. Postgres and
  NATS accept the orchestrator and workers. Redis and Qdrant accept workers only. ClickHouse
  accepts the collector, orchestrator and workers, and MinIO accepts the orchestrator, workers
  and the setup Job. The collector accepts the orchestrator and workers. The orchestrator
  accepts gRPC from workers and REST from `networkPolicy.orchestratorHttpFrom` (default: any pod
  in the namespace; add your ingress controller when `ingress.enabled`). Datastore pods may
  only send DNS (`networkPolicy.restrictDatastoreEgress`). The policies need a CNI that enforces
  them; without one they are accepted and ignored. `kubectl port-forward` is not subject to them.

## Worker data and models (S1.6)

- `worker.data.existingClaim`: a PVC you provide with the BM25 index
  (`bright_bm25_index.pkl`), `corpus.jsonl` and `datasets/<split>.jsonl`. It is mounted read-only
  at `/data` in both pools, with `HELIX_DATA_DIR=/data`. Several pods mount it, so use a
  ReadOnlyMany or ReadWriteMany claim, or keep the pods on one node. Without it the workers have
  no data and fail at startup.
- The finetune pool's `HELIX_MODELS_DIR` (`/models`) holds training output and serving
  checkpoints. `worker.finetune.models.existingClaim` mounts your PVC there.
  `worker.finetune.models.persistence.enabled` makes the chart create one
  (`<release>-finetune-models`, kept on uninstall). Otherwise it is an emptyDir, as before;
  every checkpoint is uploaded to MinIO before the job completes. With more than one replica,
  a ReadWriteOnce claim needs all pods on one node.
- The deep_research pool now gets a writable emptyDir `/models` too (`HELIX_MODELS_DIR`): it extracts
  promoted checkpoints there. It used to resolve to `<data dir>/models`, which is read-only
  once the data claim is mounted.

## Accessing services

Every Service is `ClusterIP` — private to the cluster network. Port-forwarding is
the supported access path. The dashboard now validates `Host` against a loopback
allowlist plus `HELIX_TRUSTED_HOSTS` (see the README's "Access and exposure"
note), but enabling the bundled Ingress remains unsupported non-local exposure
until auth (OIDC or basic auth, still deferred) lands.

Port-forward the REST API:

```bash
kubectl port-forward -n helix svc/helix-orchestrator 8080:8080
```

Port-forward the gRPC endpoint:

```bash
kubectl port-forward -n helix svc/helix-orchestrator 50051:50051
```

Port-forward the MinIO console:

```bash
kubectl port-forward -n helix svc/helix-minio 9101:9101
# Open http://localhost:9101 in your browser
```

## Upgrading

Helm does not carry `--set` values over to the next release, so pass every credential again or
it reverts to the public default. Read the current ones back from the release Secret:

```bash
current() { kubectl get secret -n helix helix-secrets -o "jsonpath={.data.$1}" | base64 -d; }

helm upgrade helix infra/helm/helix \
  -n helix \
  -f infra/helm/helix/values-prod.yaml \
  --set secrets.apiToken="$(current HELIX_API_TOKEN)" \
  --set secrets.grpcToken="$(current HELIX_GRPC_TOKEN)" \
  --set secrets.postgresPassword="$(current POSTGRES_PASSWORD)" \
  --set secrets.minioRootPassword="$(current MINIO_ROOT_PASSWORD)" \
  --set secrets.clickhousePassword="$(current CLICKHOUSE_PASSWORD)"
```

Add the other flags you installed with (`worker.data.existingClaim`,
`postgresql.pgdataSubdir`, and so on). If the release still uses a dev default,
`values-prod.yaml` refuses it. Pass a new value instead. For Postgres, change it in the database
first, because the server reads `POSTGRES_PASSWORD` only when it initialises an empty volume:

```bash
kubectl exec -n helix helix-postgresql-0 -- \
  psql -U helix -d helix -c "ALTER USER helix PASSWORD '<new-password>'"
```

A new API token also has to reach whatever calls the API.

### S5.4a retention upgrade

**ClickHouse.** Collector startup adds a 90-day TTL to `llm_calls` and `retrievals`
where a table TTL is absent. It leaves an existing TTL in place, so a longer period
set by an operator survives restarts. Startup queues no mutation and deletes nothing.

Under the default TTL, a row becomes eligible at midnight UTC, 90 days after the UTC
calendar date of its `start_time`. What ClickHouse deletes after the upgrade, and when:

- Rows written after the upgrade are deleted by background merges once eligible.
- Rows in pre-upgrade parts have no expiration metadata. An eligible row there is
  deleted only when a background merge rewrites its part or when an operator runs
  the catch-up below. A closed daily partition that is already a single part stays
  as it is, however old.
- `spans` already had its TTL, and `eval_events` has none. Neither changes.

Before upgrading the collector, export any `llm_calls` or `retrievals` rows older than
90 days that you need. To keep a longer period, set it on both tables first. The
collector will leave it in place. `REMOVE TTL` does not opt out: the next collector
start adds the 90-day TTL back.

```sql
ALTER TABLE llm_calls MODIFY TTL toStartOfDay(start_time) + INTERVAL 180 DAY
  SETTINGS materialize_ttl_after_modify = 0;
```

Run the catch-up in a maintenance window after upgrading the collector. First verify
the intended TTL on both tables with `SHOW CREATE TABLE`. The catch-up **permanently
deletes** eligible rows from each selected partition while it runs and initializes
expiration metadata for any remaining rows. It affects only the table and partition
named in the command. Skip this procedure on the isolated sandbox pack, which
deliberately removes those TTLs.

Connect to the application's ClickHouse database and list daily partitions that
still contain parts with no delete TTL metadata. Review their sizes before running
the catch-up.

```sql
SELECT table, partition_id, count() AS parts, sum(bytes_on_disk) AS bytes
FROM system.parts
WHERE database = currentDatabase() AND active
  AND table IN ('llm_calls', 'retrievals')
  AND rows > 0 AND delete_ttl_info_min = toDateTime(0)
GROUP BY table, partition_id
ORDER BY partition_id, table;
```

Process one table and one listed partition at a time. Replace the example partition
ID with the value from the query. Include newer partitions in the catch-up so their
pre-upgrade parts can also expire on schedule. Wait for one command to finish before
starting the next, and rerun the inventory when done.

```sql
ALTER TABLE llm_calls MATERIALIZE TTL IN PARTITION ID '20260901'
  SETTINGS mutations_sync = 1;
```

If the client disconnects or times out, check `system.mutations` in the same database
for the pending command and its `latest_fail_reason` before retrying. Use the same
procedure for Helm and Compose installations.

**MinIO.** The Helm setup job and Compose `minio-init` replace the original
tag-only rule if present. The replacement rule requires both the key prefix `2`
and the `helix-retention=span-payload` tag. Span payload keys start with the year
(`2026/12/26/<span_id>.bin`). A matching object is eligible 90 days after upload
and is deleted asynchronously by MinIO. The rule cannot match `artifacts/` or
untagged objects. If a previous setup installed the tag-only rule, run the updated
job before relying on this protection. Use `mc ilm rule ls` to review any separate
operator-managed rules.

To keep payloads longer, change the days on that rule with
`mc ilm rule edit --id <rule-id> --expire-days <days>`. Setup leaves any rule with
the same prefix and tag as it finds it, including a disabled one. Match the
ClickHouse TTL, or stored `prompt_uri` values will point at deleted blobs.

`mc ilm rule add` and `rm` read and replace the bucket's entire lifecycle
configuration, and S3 has no conditional write for it. The setup job makes no
lifecycle write when the correct rule is in place. It writes once on a new bucket and
twice when it replaces the tag-only rule. An edit by anyone else between the read
and the write of one of those commands is lost, and a setup write can be lost the
same way. Do not run Helm upgrades, Compose initialization or manual lifecycle edits
on the same bucket at the same time. Check `mc ilm rule ls` afterwards if they overlapped.

### Upgrading to the hardened chart (S4.2-S4.5b, S1.6)

Read this before you run `helm upgrade` on a release installed before this change.

1. **Postgres data location.** New installs keep PGDATA in `pgdata/` inside the volume, because
   the non-root server cannot run initdb on a mount root it does not own. An existing release
   has its data at the volume root, so set `--set postgresql.pgdataSubdir=""`. If you forget, the
   `check-pgdata` init container stops the pod with a message; it never creates an empty
   cluster on top of your data. To recover, upgrade again with the flag, then delete the stuck
   pod (`kubectl delete pod <release>-postgresql-0`): the StatefulSet does not replace it itself.
2. **File ownership.** The datastores now run as non-root uids: Postgres 999, ClickHouse 101,
   Redis 999, NATS/MinIO/Qdrant 1000. NATS, MinIO and Qdrant used to run as root, and `fsGroup`
   changes only the group (hostPath and local-path volumes ignore it altogether), so their new
   user could not write its own files. With `fixVolumeOwnership` (default `true`) each of the
   three runs a `fix-ownership` init container first: root, only `CHOWN` and `DAC_OVERRIDE`, and
   it changes only files that have another owner. It scans the volume on every pod start; you
   can set `fixVolumeOwnership=false` once the upgrade is done. A namespace that enforces the
   `restricted` Pod Security Standard rejects it: set `false` and chown the three volumes to
   1000:1000 yourself before upgrading.
3. **Client credentials change at once.** The upgrade turns on NATS auth and Redis
   requirepass and switches clients to the scoped MinIO user. Old pods without the new
   credentials are refused until they roll. The checksum annotation rolls every pod in the same
   upgrade, so expect a short gap in dispatch. The minio-setup hook runs after the new pods are
   created, so workers can crash-loop briefly until the `helix-app` user exists. The Secret's
   `NATS_URL` key is gone, replaced by `NATS_ORCHESTRATOR_URL` and `NATS_WORKER_URL`: an old
   orchestrator or worker pod that restarts or is re-created mid-rollout (eviction, HPA) stays
   in `CreateContainerConfigError` until the rollout replaces it. Anything else of yours that
   reads `NATS_URL` from the Secret has to switch.
4. **NATS state.** The `HELIX_TASKS` stream and its consumers survive. The orchestrator user may
   only create or update that one stream, and workers cannot create other streams.
5. **NetworkPolicies.** If anything outside the chart reaches a datastore or the orchestrator
   (a dashboard in another namespace, backups, metrics scraping on NATS 8222 or ClickHouse),
   add a policy for it, or set `networkPolicy.enabled=false` while you do.
6. **MinIO image.** `minio/minio` and `minio/mc` are no longer on Docker Hub. The chart
   defaults to Chainguard's `minio` and `minio-client` images, mirrored unchanged to
   `ghcr.io/tomiwaaluko/helix-minio` and `helix-minio-client` and pinned by digest
   (`minio.image`, `minio.mcImage`). They are AGPLv3: see `infra/mirror/NOTICE.md`. Override
   both to use another registry.
7. **Worker data.** Set `worker.data.existingClaim`. `HELIX_MODELS_DIR` stays `/models` for the
   finetune pool and is new for the deep_research pool.

### S5.4b task stream upgrade

1. On the release before S5.4b, complete the [task lease rollout](../../docs/api.md#task-lease-rollout).
   Set `orchestrator.taskLeases: enforce` and `worker.taskLeases: true`. Drain any queued tasks
   submitted before the outbox migration while their messages are still available. A ready task
   without an outbox row cannot be redispatched automatically. Before setting `enforce`, also
   wait for finetune jobs started by workers without task claims to finish. They leave the task
   `ready` while they run, so after `HELIX_REDISPATCH_AFTER` the sweeper publishes the task again
   and a claiming worker runs the job a second time.
2. Check `nats stream info HELIX_TASKS` using the orchestrator credentials. The seven-day age
   limit applies to existing messages, and the byte cap can evict messages as soon as the first
   new replica starts. Choose `orchestrator.tasksMaxBytes` to fit the largest stored dispatch
   and the expected backlog. The default is `1073741824` bytes (1 GiB).
3. Before starting the upgrade, check the NATS server's `max_file_store` and the account's
   JetStream file-store limit. Use the broker's `/jsz` endpoint and `nats account info` with
   credentials for the account. Ensure the cap fits both quotas, with room for other streams,
   and verify free space on the JetStream volume. The chart's default NATS PVC is 5 GiB, and
   dev Compose uses a named volume on the Docker filesystem. Both use NATS's automatic
   file-store sizing, and their bundled credentials have no separate account quota. A quota
   rejection prevents orchestrator startup and the error identifies `HELIX_TASKS_MAX_BYTES`.
   [NATS JetStream sizing](https://docs.nats.io/learn/deployment/sizing-and-resources)
4. Upgrade the orchestrators with the same lease mode and cap on all replicas. Startup creates
   the stream when absent and updates the existing Limits stream in place. The scoped
   orchestrator user can update `HELIX_TASKS`, and durable consumers keep their positions.
   With mixed modes or caps, the last successful startup determines the shared settings.
   Starting this release in `off` (the default) or `claim` removes both limits. When downgrading
   to a release that does not reconcile limits, clear them first if enforcement will be disabled.

At capacity, JetStream accepts publishes and evicts the oldest messages. An oversized dispatch
can be accepted and immediately evicted as well. In enforce mode, the sweeper uses Postgres to
recover eligible tasks whose broker messages expire or are evicted. Sustained pressure can
exhaust the redispatch budget and fail a run with `never_claimed`.
[Task stream limits](../../docs/api.md#task-stream-limits)

`make orchestrator` accepts the same override through `HELIX_TASKS_MAX_BYTES`. The sandbox
reads that variable from its run env file. The dev Compose stack supplies the scoped NATS
credentials used by the host-run orchestrator.

### Upgrading from the `research` worker pool

`worker.pool` now defaults to `deep_research`, the pool the orchestrator publishes REST runs to.
The old default, `research`, matched nothing, so those runs sat unexecuted. If your values set
`worker.pool: research`, remove it.

Before S5.4b, `HELIX_TASKS` had no age limit. A new consumer begins with the retained backlog,
which can include old REST runs. Legacy workers without task claims can also execute runs
cancelled while queued. With task claims enabled, those deliveries are superseded.

To skip that backlog, create the new workers' consumer yourself **before upgrading**, set to start
at new messages. Skipped runs stay unfinished; runs submitted after this command still execute.
You need the [`nats` CLI](https://github.com/nats-io/natscli). Keep a port-forward running in
another terminal:

```bash
kubectl port-forward -n helix svc/helix-nats 4222:4222
```

Then create the consumer as the `worker` user:

```bash
nats --server nats://127.0.0.1:4222 --user worker \
  --password "$(kubectl get secret -n helix helix-secrets -o 'jsonpath={.data.NATS_WORKER_PASSWORD}' | base64 -d)" \
  consumer add HELIX_TASKS worker-deep_research-pull --pull --deliver new \
  --filter helix.tasks.dispatch.deep_research --ack explicit --wait 30s --max-deliver 5 --defaults
```

A release from before the hardened chart has no NATS auth: leave out `--user` and `--password`.
The workers take `--wait` and `--max-deliver` from the consumer, so change them if you set
`HELIX_NATS_ACK_WAIT_S` or `HELIX_NATS_MAX_DELIVER`.

With Docker Compose the `nats_data` volume keeps the backlog too. With the stack up, and before
starting a new worker:

```bash
nats --server nats://worker:worker-dev@127.0.0.1:4222 \
  consumer add HELIX_TASKS worker-deep_research-pull --pull --deliver new \
  --filter helix.tasks.dispatch.deep_research --ack explicit --wait 30s --max-deliver 5 --defaults
```

The old `worker-research-pull` consumer (or `worker-research`) is left behind and does no harm.
Neither NATS user may delete it or purge the stream.

### Rolling back past the hardened chart

`helm rollback` restores the old manifests, and they name `minio/minio:latest`, which Docker Hub
no longer serves (a node that still has it cached keeps working). Point MinIO at the pinned
image and keep it on a uid that owns the data, then replace the stuck pod:

```bash
helm rollback helix <revision> -n helix
kubectl set image -n helix statefulset/helix-minio minio=<minio.image from values.yaml>
kubectl patch -n helix statefulset/helix-minio --type=merge \
  -p '{"spec":{"template":{"spec":{"securityContext":{"runAsUser":1000,"runAsGroup":1000}}}}}'
kubectl delete pod -n helix helix-minio-0
```

The old chart's NATS and Qdrant run as root again and read the data as it is, and the Secret
gets `NATS_URL` back. NATS auth, Redis requirepass and the NetworkPolicies are gone after a
rollback. Upgrading again repairs the ownership of anything written in between.
If the old revision's worker image predates S5.1, follow
[Rolling back the workers](#rolling-back-the-workers) first.

## Rolling back the workers

A worker from before S5.3 cannot load a checkpoint promoted by an S5.3 worker, because each
execution now uploads under its own key. Before rolling back past S5.3, point `corpus.active` back
at a collection that an older worker promoted, and do not run a finetune job while old and new
workers are both serving. Upgrade the orchestrator before the workers: an older one never reports
cancellations, so a cancelled finetune job can still promote.

A worker image from before S5.1 (ack after report) recreates the push consumer `worker-<pool>`,
which replays every task the pool ever received, `finetune_job` included. Do this first, with the
[`nats` CLI](https://github.com/nats-io/natscli) pointed at the cluster's NATS. Pools are
`deep_research` (`worker.pool`) and `finetune_job`.

Steps 4 and 5 need a NATS user that may purge and delete consumers. Neither chart user may,
and the chart defines no other (open item in ISSUES.md).

1. Stop submitting runs and finetune jobs.
2. Drain: wait until `nats consumer info HELIX_TASKS worker-<pool>-pull` shows no unprocessed
   messages and no outstanding acks, and no finetune job is still running (those are acked before
   they run, so the consumer does not show them).
3. Stop the workers:
   `kubectl scale -n helix deployment/helix-worker deployment/helix-worker-finetune --replicas=0`
4. For each pool, purge its subject:
   `nats stream purge HELIX_TASKS --subject helix.tasks.dispatch.<pool>`.
   This discards anything not drained; those tasks stay unfinished.
5. For each pool, delete the pull consumer, so that a later upgrade does not redeliver what the old
   workers ran: `nats consumer rm HELIX_TASKS worker-<pool>-pull`. Only do this with the workers
   stopped and the subject purged.
6. Start the old workers: `helm rollback helix <revision> -n helix`.

## Uninstalling

```bash
helm uninstall helix -n helix
# PVCs are NOT deleted automatically; remove them manually if desired:
kubectl delete pvc -n helix -l app.kubernetes.io/instance=helix
```

## Key values

| Key | Default | Description |
|-----|---------|-------------|
| `secrets.rejectDevDefaults` | `false` (`true` in `values-prod.yaml`) | Fail the render on empty or default credentials |
| `fixVolumeOwnership` | `true` | Root init container that chowns the NATS, Qdrant and MinIO volumes |
| `worker.tmpSizeLimit` | `10Gi` | Cap on each worker's `/tmp` (span log, model caches); over it the pod is evicted |
| `secrets.apiToken` | `dev-token` | HELIX_API_TOKEN (required) |
| `secrets.grpcToken` | `dev-grpc-token` | HELIX_GRPC_TOKEN shared by orchestrator and workers (required; override in production) |
| `secrets.postgresPassword` | `helix` | PostgreSQL password |
| `secrets.minioRootPassword` | `helixhelix` | MinIO root password (server and setup Job only) |
| `secrets.natsOrchestratorPassword` / `natsWorkerPassword` | generated | NATS role passwords |
| `secrets.redisPassword` | generated | Redis `requirepass` |
| `secrets.minioAppPassword` | generated | Scoped MinIO app user (`minio.appUser`) password |
| `networkPolicy.enabled` | `true` | Ingress allow-lists and datastore egress (DNS only) |
| `worker.data.existingClaim` | `""` | PVC with the worker data (`HELIX_DATA_DIR`) |
| `worker.finetune.models.existingClaim` | `""` | PVC for the finetune pool's `/models` |
| `orchestrator.enabled` / `collector.enabled` / `worker.enabled` | `true` | Render the app Deployments |
| `orchestrator.replicaCount` | `1` | Orchestrator pod count |
| `orchestrator.taskLeases` | `off` | Use `claim` then `enforce` in the [task lease rollout](../../docs/api.md#task-lease-rollout). |
| `orchestrator.redispatchAfter` | `15m` | Age before the sweeper republishes a delivery that remains ready. |
| `orchestrator.tasksMaxBytes` | `1073741824` | Positive byte cap across all pools in `HELIX_TASKS` in enforce mode. The oldest messages are evicted at capacity. |
| `worker.taskLeases` | `false` | Both worker pools claim a task lease before running a task. Step 2 of the rollout. |
| `worker.replicaCount` | `1` | Research worker pod count |
| `worker.finetune.replicaCount` | `1` | Finetune worker pod count |
| `postgresql.storage` | `10Gi` | Postgres PVC size |
| `clickhouse.storage` | `20Gi` | ClickHouse PVC size |
| `minio.storage` | `20Gi` | MinIO PVC size |
| `qdrant.storage` | `10Gi` | Qdrant PVC size |
| `orchestrator.autoscaling.enabled` | `false` | Orchestrator HPA (needs metrics-server) |
| `orchestrator.pdb.enabled` | `false` | Orchestrator PodDisruptionBudget |
| `ingress.enabled` | `false` | Expose the orchestrator REST API via Ingress |
| `ingress.host` | `helix.local` | Ingress host (set for your cluster) |

The chart sets neither `S3_REGION` nor `S3_PUBLIC_ENDPOINT`. The orchestrator signs presigned
URLs for `us-east-1` and for the in-cluster `S3_ENDPOINT` host, which is right for the bundled
MinIO. For any other object store or region, or to make links reachable from browsers, the
orchestrator needs both variables (and the workers need `S3_REGION`). The chart has no
values hook for extra env yet, so that means editing the deployment templates.

The production values file (`values-prod.yaml`) enables the orchestrator HPA (2–6 replicas)
and PodDisruptionBudget. It leaves Ingress disabled (see [Accessing services](#accessing-services)).

For the full list see `infra/helm/helix/values.yaml`. Production overrides
(higher replicas, resource requests/limits, storageClassName) are in
`infra/helm/helix/values-prod.yaml`.
