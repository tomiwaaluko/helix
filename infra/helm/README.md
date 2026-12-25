# Helix Helm Chart

Production-ready Helm chart for the full Helix stack. Covers all nine
components that are defined in `infra/compose/docker-compose.yml`.

## Components

| Component | Kind | Notes |
|-----------|------|-------|
| orchestrator | Deployment | Go REST + gRPC control plane |
| collector | Deployment | Go OTel/OTLP span ingestion |
| worker (research) | Deployment | Python deep_research pool |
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

## Quick start (dev/local)

```bash
helm install helix infra/helm/helix \
  -n helix \
  --create-namespace \
  --set secrets.apiToken=<your-token>
```

## Production install

```bash
helm install helix infra/helm/helix \
  -n helix \
  --create-namespace \
  -f infra/helm/helix/values-prod.yaml \
  --set secrets.apiToken=<your-token> \
  --set secrets.grpcToken=<strong-token> \
  --set secrets.postgresPassword=<strong-password> \
  --set secrets.minioRootPassword=<strong-password>
```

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
cluster (datastores only, until the application images are published; see the job comment in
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
  credentials are used only by the MinIO server and the hook.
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
- The research pool now gets a writable emptyDir `/models` too (`HELIX_MODELS_DIR`): it extracts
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

```bash
helm upgrade helix infra/helm/helix \
  -n helix \
  -f infra/helm/helix/values-prod.yaml \
  --set secrets.apiToken=<your-token> \
  --set secrets.grpcToken=<strong-token>
```

### Upgrading to the hardened chart (S4.2-S4.5b, S1.6)

Read this before you run `helm upgrade` on a release installed before this change.

1. **Postgres data location.** New installs keep PGDATA in `pgdata/` inside the volume, because
   the non-root server cannot run initdb on a mount root it does not own. An existing release
   has its data at the volume root, so set `--set postgresql.pgdataSubdir=""`. If you forget, the
   `check-pgdata` init container stops the pod with a message; it never creates an empty
   cluster on top of your data.
2. **File ownership.** The datastores now run as non-root uids: Postgres 999, ClickHouse 101,
   Redis 999, NATS/MinIO/Qdrant 1000. `fsGroup` with `fsGroupChangePolicy: OnRootMismatch`
   re-owns existing volumes on first start. Storage that ignores fsGroup (hostPath,
   local-path, some NFS) leaves root-owned files the new user cannot write, and the pod
   crash-loops. Chown the data to the uid above first, or set that component's
   `podSecurityContext.runAsUser: 0` and `runAsNonRoot: false` until you can.
3. **Client credentials change at once.** The upgrade turns on NATS auth and Redis
   requirepass and switches clients to the scoped MinIO user. Old pods without the new
   credentials are refused until they roll. The checksum annotation rolls every pod in the same
   upgrade, so expect a short gap in dispatch. The minio-setup hook runs after the new pods are
   created, so workers can crash-loop briefly until the `helix-app` user exists.
4. **NATS state.** The `HELIX_TASKS` stream and its consumers survive. The orchestrator user may
   only create or update that one stream, and workers cannot create other streams.
5. **NetworkPolicies.** If anything outside the chart reaches a datastore or the orchestrator
   (a dashboard in another namespace, backups, metrics scraping on NATS 8222 or ClickHouse),
   add a policy for it, or set `networkPolicy.enabled=false` while you do.
6. **MinIO image.** `minio/minio` and `minio/mc` are no longer on Docker Hub. The chart
   defaults to Chainguard's `minio` and `minio-client` images, pinned by digest (`minio.image`,
   `minio.mcImage`). Override both to use another registry or your own mirror.
7. **Worker data.** Set `worker.data.existingClaim`. `HELIX_MODELS_DIR` stays `/models` for the
   finetune pool and is new for the research pool.

## Uninstalling

```bash
helm uninstall helix -n helix
# PVCs are NOT deleted automatically; remove them manually if desired:
kubectl delete pvc -n helix -l app.kubernetes.io/instance=helix
```

## Key values

| Key | Default | Description |
|-----|---------|-------------|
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
