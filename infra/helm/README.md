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

## Rolling back the workers

A worker image from before S5.1 (ack after report) recreates the push consumer `worker-<pool>`,
which replays every task the pool ever received, `finetune_job` included. Do this first, with the
[`nats` CLI](https://github.com/nats-io/natscli) pointed at the cluster's NATS. Pools are
`research` (`worker.pool`) and `finetune_job`.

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
| `secrets.apiToken` | `dev-token` | HELIX_API_TOKEN (required) |
| `secrets.grpcToken` | `dev-grpc-token` | HELIX_GRPC_TOKEN shared by orchestrator and workers (required; override in production) |
| `secrets.postgresPassword` | `helix` | PostgreSQL password |
| `secrets.minioRootPassword` | `helixhelix` | MinIO root password |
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
