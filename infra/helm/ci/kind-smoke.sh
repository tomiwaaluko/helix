#!/usr/bin/env bash
# Install the chart into the current kind cluster and prove: the datastores start with auth,
# security contexts and NetworkPolicies on; the right credentials work and missing or wrong
# ones are refused; NetworkPolicies are enforced; an upgrade keeps the generated passwords.
# Used by the helm-kind job in .github/workflows/helm-lint.yml. Needs helm, kubectl, go and a
# python with nats-py, redis and boto3.
set -euo pipefail

NS=helix
REL=helix
CHART=infra/helm/helix
VALUES=infra/helm/ci/values-kind.yaml
fail=0
pass() { echo "PASS $*"; }
bad() { echo "FAIL $*"; fail=1; }

secret() { kubectl get secret -n "$NS" "$REL-secrets" -o "jsonpath={.data.$1}" | base64 -d; }

echo "::group::helm install"
helm install "$REL" "$CHART" -n "$NS" --create-namespace -f "$VALUES" --wait --timeout 10m
kubectl get pods -n "$NS" -o wide
echo "::endgroup::"

echo "::group::MinIO provisioning hook"
kubectl wait -n "$NS" --for=condition=complete "job/$REL-minio-setup" --timeout=60s \
  && pass "minio-setup hook completed" || bad "minio-setup hook completed"
kubectl logs -n "$NS" "job/$REL-minio-setup" | grep -v -i password || true
echo "::endgroup::"

echo "::group::security contexts"
for c in postgresql nats redis clickhouse minio qdrant; do
  pod=$(kubectl get pod -n "$NS" -l "app.kubernetes.io/component=$c" -o jsonpath='{.items[0].metadata.name}')
  uid=$(kubectl exec -n "$NS" "$pod" -- sh -c 'id -u' 2>/dev/null || echo "?")
  [[ "$uid" =~ ^[0-9]+$ && "$uid" != 0 ]] && pass "$c runs as uid $uid" || bad "$c runs as non-root (got '$uid')"
  ro=$(kubectl get pod -n "$NS" "$pod" -o jsonpath='{.spec.containers[0].securityContext.readOnlyRootFilesystem}')
  ape=$(kubectl get pod -n "$NS" "$pod" -o jsonpath='{.spec.containers[0].securityContext.allowPrivilegeEscalation}')
  caps=$(kubectl get pod -n "$NS" "$pod" -o jsonpath='{.spec.containers[0].securityContext.capabilities.drop}')
  seccomp=$(kubectl get pod -n "$NS" "$pod" -o jsonpath='{.spec.securityContext.seccompProfile.type}')
  [[ "$ape" == false && "$caps" == *ALL* && "$seccomp" == RuntimeDefault ]] \
    && pass "$c: no privilege escalation, caps dropped, RuntimeDefault seccomp (readOnlyRootFilesystem=$ro)" \
    || bad "$c: securityContext (ape=$ape caps=$caps seccomp=$seccomp)"
done
echo "::endgroup::"

echo "::group::NetworkPolicy enforcement"
# probe NAME COMPONENT TARGET PORT: run a busybox pod with the release labels and a component.
probe() {
  local name=$1 component=$2 target=$3 port=$4
  kubectl run "$name" -n "$NS" --image=busybox:1.36 --restart=Never \
    --labels="app.kubernetes.io/name=helix,app.kubernetes.io/instance=$REL,app.kubernetes.io/component=$component" \
    --command -- sh -c "nc -z -w 5 $target $port" >/dev/null
  local phase="" i
  for i in $(seq 1 60); do
    phase=$(kubectl get pod -n "$NS" "$name" -o jsonpath='{.status.phase}')
    [[ "$phase" == Succeeded || "$phase" == Failed ]] && break
    sleep 1
  done
  [[ "$phase" == Succeeded ]] && echo open || echo closed
  kubectl delete pod -n "$NS" "$name" --wait=false >/dev/null
}
[[ $(probe np-worker-redis worker "$REL-redis" 6379) == open ]] && pass "worker label reaches redis" || bad "worker label reaches redis"
[[ $(probe np-other-redis intruder "$REL-redis" 6379) == closed ]] && pass "other pod cannot reach redis" || bad "other pod cannot reach redis"
[[ $(probe np-worker-nats worker "$REL-nats" 4222) == open ]] && pass "worker label reaches nats" || bad "worker label reaches nats"
[[ $(probe np-collector-nats collector "$REL-nats" 4222) == closed ]] && pass "collector label cannot reach nats" || bad "collector label cannot reach nats"
[[ $(probe np-other-pg intruder "$REL-postgresql" 5432) == closed ]] && pass "other pod cannot reach postgres" || bad "other pod cannot reach postgres"
[[ $(probe np-orch-minio orchestrator "$REL-minio" 9100) == open ]] && pass "orchestrator label reaches minio" || bad "orchestrator label reaches minio"
[[ $(probe np-other-minio intruder "$REL-minio" 9100) == closed ]] && pass "other pod cannot reach minio" || bad "other pod cannot reach minio"
# Datastore egress: an open listener in another namespace, reached from an unrestricted pod but
# not from the NATS pod.
kubectl create namespace np-target >/dev/null
kubectl run listener -n np-target --image=busybox:1.36 --port=8080 --command -- sh -c 'while true; do nc -l -p 8080 -e true; done' >/dev/null
kubectl expose pod listener -n np-target --port=8080 >/dev/null
kubectl wait -n np-target --for=condition=Ready pod/listener --timeout=60s >/dev/null
[[ $(probe np-free intruder listener.np-target 8080) == open ]] && pass "listener reachable from an unrestricted pod" || bad "listener reachable from an unrestricted pod"
natspod=$(kubectl get pod -n "$NS" -l app.kubernetes.io/component=nats -o jsonpath='{.items[0].metadata.name}')
if kubectl exec -n "$NS" "$natspod" -- sh -c 'nc -z -w 5 listener.np-target 8080' >/dev/null 2>&1; then
  bad "datastore egress is blocked (nats reached the listener)"
else
  # Resolution through the cluster DNS (nslookup also exits non-zero on a missing AAAA record).
  dns=$(kubectl exec -n "$NS" "$natspod" -- sh -c 'nslookup listener.np-target.svc.cluster.local 2>&1' || true)
  if echo "$dns" | grep -A3 'Name:.*listener.np-target' | grep -q 'Address'; then
    pass "datastore egress blocked, DNS still allowed"
  else
    echo "$dns"; bad "datastore DNS still allowed"
  fi
fi
echo "::endgroup::"

echo "::group::client auth (port-forwarded)"
# kubectl port-forward exits ("lost connection to pod") when the server resets a forwarded
# connection, as nats-server can when it refuses credentials, so each forward is restarted.
forward() { # SERVICE PORT
  while true; do
    kubectl port-forward -n "$NS" "svc/$REL-$1" "$2:$2" >>"/tmp/pf-$1.log" 2>&1 || true
    sleep 0.5
  done
}
stop_forwards() {
  kill $(jobs -p) 2>/dev/null || true # the restart loops first, then their kubectl children
  pkill -f "kubectl port-forward -n $NS " 2>/dev/null || true
}
trap stop_forwards EXIT
forward nats 4222 &
forward redis 6379 &
forward minio 9100 &
sleep 5
local_url() { sed -E "s#@$REL-(nats|redis):#@127.0.0.1:#"; }
orch_url=$(secret NATS_ORCHESTRATOR_URL | local_url)
worker_url=$(secret NATS_WORKER_URL | local_url)
redis_url=$(secret REDIS_URL | local_url)
export KIND_NATS_ORCHESTRATOR_URL=$orch_url KIND_NATS_WORKER_URL=$worker_url
export KIND_NATS_ANON_URL=nats://127.0.0.1:4222
export KIND_NATS_WRONG_URL=nats://worker:wrong-password@127.0.0.1:4222
go test -tags kindsmoke ./internal/dispatch/ -run '^TestKind_' -count=1 -timeout 120s -v || fail=1

export NATS_URL=$worker_url REDIS_URL=$redis_url
export KIND_REDIS_ANON_URL=redis://127.0.0.1:6379/0
export KIND_REDIS_WRONG_URL=redis://:wrong-password@127.0.0.1:6379/0
export S3_ENDPOINT=http://127.0.0.1:9100
S3_ACCESS_KEY=$(secret S3_ACCESS_KEY)
S3_SECRET_KEY=$(secret S3_SECRET_KEY)
KIND_MINIO_ROOT_USER=$(secret MINIO_ROOT_USER)
export S3_ACCESS_KEY S3_SECRET_KEY KIND_MINIO_ROOT_USER
timeout 300 env PYTHONPATH=worker python -u infra/helm/ci/smoke_clients.py || fail=1
stop_forwards
echo "::endgroup::"

echo "::group::helm upgrade keeps generated passwords"
before=$(kubectl get secret -n "$NS" "$REL-secrets" -o jsonpath='{.data}' | sha256sum)
redis_pod=$(kubectl get pod -n "$NS" -l app.kubernetes.io/component=redis -o jsonpath='{.items[0].metadata.uid}')
helm upgrade "$REL" "$CHART" -n "$NS" -f "$VALUES" --wait --timeout 10m
after=$(kubectl get secret -n "$NS" "$REL-secrets" -o jsonpath='{.data}' | sha256sum)
[[ "$before" == "$after" ]] && pass "secret unchanged across upgrade" || bad "secret unchanged across upgrade"
[[ $(kubectl get pod -n "$NS" -l app.kubernetes.io/component=redis -o jsonpath='{.items[0].metadata.uid}') == "$redis_pod" ]] \
  && pass "datastore pods not restarted by the upgrade" || bad "datastore pods not restarted by the upgrade"
kubectl wait -n "$NS" --for=condition=complete "job/$REL-minio-setup" --timeout=60s \
  && pass "minio-setup hook re-ran on upgrade" || bad "minio-setup hook re-ran on upgrade"
echo "::endgroup::"

if [[ $fail != 0 ]]; then
  echo "::group::diagnostics"
  kubectl get pods,jobs,networkpolicies -n "$NS" -o wide || true
  for p in $(kubectl get pods -n "$NS" -o name); do
    echo "--- $p"
    kubectl logs -n "$NS" "$p" --all-containers --tail=50 | grep -v -i password || true
  done
  kubectl get events -n "$NS" --sort-by=.lastTimestamp | tail -40 || true
  tail -n 20 /tmp/pf-*.log || true
  echo "::endgroup::"
  echo "kind smoke: FAILED"
  exit 1
fi
echo "kind smoke: all checks passed"
