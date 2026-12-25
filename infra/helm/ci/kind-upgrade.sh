#!/usr/bin/env bash
# Upgrade an install of the pre-hardening chart (no securityContext, datastores running as root,
# default passwords) to this chart, and prove the datastores come back with their data. kind's
# local-path volumes ignore fsGroup, so this is the case where root-owned files stay root-owned.
# Then run the documented rollback and upgrade once more.
# Used by the helm-kind-upgrade job in .github/workflows/helm-lint.yml. Needs helm, kubectl,
# docker (to read ownership on the kind node) and a python with nats-py and boto3.
set -euo pipefail

NS=helix
REL=helix
CHART=infra/helm/helix
VALUES=infra/helm/ci/values-kind.yaml
NODE=${KIND_NODE:-helix-control-plane}
# The last master commit before the chart hardening. Fixed, so the test still upgrades from the
# old chart after this change is merged.
OLD_REF=c7d1082ea226355f8bc4da081e6c4e7e4e61efd3
fail=0
pass() { echo "PASS $*"; }
bad() { echo "FAIL $*"; fail=1; }

secret() { kubectl get secret -n "$NS" "$REL-secrets" -o "jsonpath={.data.$1}" | base64 -d; }
# Numeric owners of everything in one component's volume, read on the kind node.
owners() {
  docker exec "$NODE" sh -c "find /var/local-path-provisioner/*_${NS}_*-$REL-$1-0 -mindepth 1 -printf '%U\n' | sort | uniq -c" \
    | tr '\n' ' '
}
forward() { # SERVICE PORT
  kubectl port-forward -n "$NS" "svc/$REL-$1" "$2:$2" >>"/tmp/pf-$1.log" 2>&1 &
}
stop_forwards() {
  kill $(jobs -p) 2>/dev/null || true
  wait 2>/dev/null || true
}
trap stop_forwards EXIT

rollouts() {
  for s in postgresql nats clickhouse minio qdrant; do
    kubectl rollout status -n "$NS" "statefulset/$REL-$s" --timeout=4m \
      && pass "$s rolled out" || bad "$s rolled out"
  done
  kubectl rollout status -n "$NS" "deployment/$REL-redis" --timeout=2m \
    && pass "redis rolled out" || bad "redis rolled out"
  for s in nats minio qdrant; do echo "$s volume owners (count uid): $(owners "$s")"; done
}

# The command from infra/helm/README.md, Upgrading: current credentials are passed back in.
upgrade() {
  helm upgrade "$REL" "$CHART" -n "$NS" -f "$VALUES" --timeout 6m \
    --set postgresql.pgdataSubdir="" \
    --set secrets.apiToken="$(secret HELIX_API_TOKEN)" \
    --set secrets.grpcToken="$(secret HELIX_GRPC_TOKEN)" \
    --set secrets.postgresPassword="$(secret POSTGRES_PASSWORD)" \
    --set secrets.minioRootPassword="$(secret MINIO_ROOT_PASSWORD)" \
    && pass "helm upgrade" || bad "helm upgrade"
}

check_data() {
  row=$(kubectl exec -n "$NS" "$REL-postgresql-0" -- psql -U helix -d helix -tAc 'select x from upgrade_marker' || true)
  [[ "$row" == 42 ]] && pass "postgres row survived" || bad "postgres row survived"
  jsz=$(kubectl exec -n "$NS" "$REL-nats-0" -- wget -qO- 'http://127.0.0.1:8222/jsz?streams=true' || true)
  echo "$jsz" | python -c '
import json, sys
streams = [s for a in json.load(sys.stdin).get("account_details", []) for s in a.get("stream_detail", [])]
ok = any(s["name"] == "HELIX_TASKS" and s["state"]["messages"] == 1 for s in streams)
sys.exit(0 if ok else 1)' && pass "nats stream and message survived" || { echo "$jsz"; bad "nats stream and message survived"; }
  forward minio 9100
  forward qdrant 6333
  sleep 5
  S3_ACCESS_KEY=$(secret S3_ACCESS_KEY) S3_SECRET_KEY=$(secret S3_SECRET_KEY) \
    timeout 120 python -u infra/helm/ci/upgrade_data.py check || bad "minio object and qdrant point survived"
  stop_forwards
}

old=$(mktemp -d)
git cat-file -e "$OLD_REF^{commit}" 2>/dev/null || git fetch -q --depth=1 origin "$OLD_REF"
git archive "$OLD_REF" "$CHART" | tar -x -C "$old"
# The old default MinIO image (minio/minio) is gone from Docker Hub: use this chart's pin.
minio_image=$(awk '/^minio:/{f=1} f && $1 == "image:" {print $2; exit}' "$CHART/values.yaml" | tr -d '"')

echo "::group::install the pre-hardening chart"
helm install "$REL" "$old/$CHART" -n "$NS" --create-namespace \
  --set orchestrator.replicaCount=0 --set collector.replicaCount=0 \
  --set worker.replicaCount=0 --set worker.finetune.replicaCount=0 \
  --set postgresql.storage=1Gi --set nats.storage=1Gi --set clickhouse.storage=2Gi \
  --set minio.storage=1Gi --set qdrant.storage=1Gi --set minio.image="$minio_image"
# The pinned image runs as 65532, the old minio/minio ran as root: force root on a fresh volume.
kubectl scale -n "$NS" "statefulset/$REL-minio" --replicas=0
kubectl wait -n "$NS" --for=delete "pod/$REL-minio-0" --timeout=120s || true
kubectl delete pvc -n "$NS" "data-$REL-minio-0" --wait=true
kubectl patch -n "$NS" "statefulset/$REL-minio" --type=merge \
  -p '{"spec":{"template":{"spec":{"securityContext":{"runAsUser":0}}}}}'
kubectl scale -n "$NS" "statefulset/$REL-minio" --replicas=1
for s in postgresql nats clickhouse minio qdrant; do
  kubectl rollout status -n "$NS" "statefulset/$REL-$s" --timeout=5m
done
echo "::endgroup::"

echo "::group::seed data"
forward nats 4222
forward minio 9100
forward qdrant 6333
sleep 5
python -u infra/helm/ci/upgrade_data.py seed
kubectl exec -n "$NS" "$REL-postgresql-0" -- psql -U helix -d helix -v ON_ERROR_STOP=1 \
  -c 'create table upgrade_marker (x int); insert into upgrade_marker values (42);'
stop_forwards
for s in nats minio qdrant; do echo "$s volume owners (count uid): $(owners "$s")"; done
echo "::endgroup::"

echo "::group::helm upgrade to this chart"
upgrade
rollouts
echo "::endgroup::"

echo "::group::data survived the upgrade"
check_data
echo "::endgroup::"

# Only meaningful after a good upgrade; on failure go straight to the diagnostics.
if [[ $fail == 0 ]]; then
  echo "::group::roll back (infra/helm/README.md, Rolling back)"
  helm rollback "$REL" 1 -n "$NS" && pass "helm rollback" || bad "helm rollback"
  kubectl set image -n "$NS" "statefulset/$REL-minio" "minio=$minio_image"
  kubectl patch -n "$NS" "statefulset/$REL-minio" --type=merge \
    -p '{"spec":{"template":{"spec":{"securityContext":{"runAsUser":1000,"runAsGroup":1000}}}}}'
  kubectl delete pod -n "$NS" "$REL-minio-0" --ignore-not-found
  rollouts
  check_data
  echo "::endgroup::"

  echo "::group::upgrade again after the rollback"
  upgrade
  rollouts
  check_data
  echo "::endgroup::"
fi

if [[ $fail != 0 ]]; then
  echo "::group::diagnostics"
  kubectl get pods,jobs,statefulsets -n "$NS" -o wide || true
  for p in $(kubectl get pods -n "$NS" -o name); do
    echo "--- $p"
    kubectl logs -n "$NS" "$p" --all-containers --tail=25 | grep -v -i password || true
    kubectl logs -n "$NS" "$p" --previous --tail=15 2>/dev/null | grep -v -i password || true
  done
  kubectl get events -n "$NS" --sort-by=.lastTimestamp | tail -40 || true
  echo "::endgroup::"
  echo "kind upgrade: FAILED"
  exit 1
fi
echo "kind upgrade: all checks passed"
