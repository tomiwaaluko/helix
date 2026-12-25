#!/usr/bin/env bash
# Connected startup test for the helix-orchestrator, helix-collector and helix-web images, run by
# .github/workflows/images.yml on Linux runners against Postgres 15, ClickHouse 24.3 and NATS 2.10.
# It never builds, pulls, tags or pushes (containers are created with --pull never) and uses host
# networking, so it is Linux-only. It checks that:
#   - the orchestrator applies migrations, passes /healthz and /readyz, and serves an authorized
#     GET /api/v1/runs (Postgres, NATS JetStream and ClickHouse all wired);
#   - the collector creates its ClickHouse schema and accepts OTLP/gRPC, and one exported span
#     (internal/otlp/image_smoke_test.go, build tag imagesmoke) lands as a row in ClickHouse;
#   - the dashboard proxies GET /api/runs to the orchestrator with the bearer token;
#   - no container log contains any SECRET_MARKERS value (the dummy credentials in the URLs).
# It then records each image's size and each container's memory after IDLE_SECONDS idle to REPORT.
#
# Required: ORCHESTRATOR_IMAGE COLLECTOR_IMAGE WEB_IMAGE DATABASE_URL NATS_URL CLICKHOUSE_URL
#           CLICKHOUSE_USER CLICKHOUSE_PASSWORD HELIX_API_TOKEN SECRET_MARKERS (comma-separated)
# Optional: CLICKHOUSE_HTTP (http://127.0.0.1:8123), IDLE_SECONDS (30), READY_TIMEOUT (90),
#           REPORT (file to append a markdown table to), GO (go).
set -euo pipefail

fail() { echo "connected_smoke: FAIL: $*" >&2; exit 1; }
ok() { echo "connected_smoke: ok: $*"; }

for v in ORCHESTRATOR_IMAGE COLLECTOR_IMAGE WEB_IMAGE DATABASE_URL NATS_URL CLICKHOUSE_URL \
  CLICKHOUSE_USER CLICKHOUSE_PASSWORD HELIX_API_TOKEN SECRET_MARKERS; do
  [[ -n ${!v:-} ]] || fail "$v must be set"
done
CLICKHOUSE_HTTP=${CLICKHOUSE_HTTP:-http://127.0.0.1:8123}
IDLE_SECONDS=${IDLE_SECONDS:-30}
READY_TIMEOUT=${READY_TIMEOUT:-90}
GO=${GO:-go}
REPORT=${REPORT:-/dev/null}
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
label="helix.connected-smoke=$$-$RANDOM"
IFS=, read -r -a markers <<<"$SECRET_MARKERS"

CIDS=()
# Masks every marker, so a failure can print logs without echoing a credential.
mask() {
  local text=$1 m
  for m in "${markers[@]}"; do [[ -z $m ]] || text=${text//"$m"/<masked>}; done
  printf '%s\n' "$text"
}
dump_logs() {
  local id
  for id in "${CIDS[@]}"; do
    echo "----- logs: $(docker inspect -f '{{.Config.Image}}' "$id" 2>/dev/null || echo "$id") -----" >&2
    mask "$(logs "$id")" >&2
  done
}
cleanup() {
  local rc=$?
  trap - EXIT
  ((rc == 0)) || dump_logs
  ((${#CIDS[@]} == 0)) || docker rm -f "${CIDS[@]}" >/dev/null 2>&1 || true
  exit "$rc"
}
trap cleanup EXIT

CID=""
run() { # image, then docker run arguments; sets CID (no subshell, so CIDS keeps every ID)
  local image=$1
  shift
  CID=$(docker run -d --pull never --label "$label" --network host --cap-drop ALL \
    --security-opt no-new-privileges "$@" "$image") || fail "could not start $image"
  CIDS+=("$CID")
}
logs() { docker logs "$1" 2>&1 || true; }
wait_http() { # what, want-status, curl arguments...
  local what=$1 want=$2 code deadline=$((SECONDS + READY_TIMEOUT))
  shift 2
  until code=$(curl -q -s -o /dev/null --noproxy '*' --max-time 5 -w '%{http_code}' "$@") && [[ $code == "$want" ]]; do
    ((SECONDS < deadline)) || fail "$what: wanted HTTP $want within ${READY_TIMEOUT}s, last got ${code:-none}"
    for id in "${CIDS[@]}"; do
      [[ $(docker inspect -f '{{.State.Running}}' "$id") == true ]] || fail "$what: container $id exited"
    done
    sleep 1
  done
  ok "$what -> $want"
}
ch_query() { # sql
  curl -q -s -f --noproxy '*' --max-time 10 -H "X-ClickHouse-User: $CLICKHOUSE_USER" \
    -H "X-ClickHouse-Key: $CLICKHOUSE_PASSWORD" --data-binary "$1" "$CLICKHOUSE_HTTP/"
}

run "$ORCHESTRATOR_IMAGE" --read-only -e DATABASE_URL -e NATS_URL -e CLICKHOUSE_URL -e HELIX_API_TOKEN \
  -e BIND_ADDR=127.0.0.1 -e HTTP_PORT=8080 -e GRPC_PORT=50051
orch=$CID
wait_http "orchestrator /readyz" 200 http://127.0.0.1:8080/readyz
wait_http "orchestrator /healthz" 200 http://127.0.0.1:8080/healthz
wait_http "orchestrator GET /api/v1/runs without a token" 401 http://127.0.0.1:8080/api/v1/runs
wait_http "orchestrator GET /api/v1/runs with the token" 200 \
  -H "Authorization: Bearer $HELIX_API_TOKEN" http://127.0.0.1:8080/api/v1/runs
grep -q '"msg":"trace endpoint enabled"' <<<"$(logs "$orch")" ||
  fail "orchestrator did not enable the ClickHouse trace endpoint"
ok "orchestrator: migrations applied, NATS and ClickHouse connected"

run "$COLLECTOR_IMAGE" --read-only -e CLICKHOUSE_URL -e BIND_ADDR=127.0.0.1 -e OTLP_GRPC_PORT=4317
coll=$CID
deadline=$((SECONDS + READY_TIMEOUT))
until grep -q '"msg":"otlp grpc server starting"' <<<"$(logs "$coll")"; do
  ((SECONDS < deadline)) || fail "collector did not start its OTLP server within ${READY_TIMEOUT}s"
  [[ $(docker inspect -f '{{.State.Running}}' "$coll") == true ]] || fail "collector exited"
  sleep 1
done
ok "collector: ClickHouse schema ready, OTLP/gRPC listening"

trace_id=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
[[ $trace_id =~ ^[0-9a-f]{32}$ ]] || fail "could not make a trace ID"
(cd "$repo" && HELIX_SMOKE_OTLP_ADDR=127.0.0.1:4317 HELIX_SMOKE_TRACE_ID=$trace_id \
  "$GO" test -tags imagesmoke -run '^TestExportSmokeSpan$' -count=1 ./internal/otlp/) ||
  fail "OTLP export to the collector failed"
deadline=$((SECONDS + 30))
until [[ $(ch_query "SELECT count() FROM spans WHERE trace_id = '$trace_id' AND name = 'image-smoke' AND service_name = 'helix-image-smoke'") == 1 ]]; do
  ((SECONDS < deadline)) || fail "span $trace_id did not reach ClickHouse within 30s"
  sleep 1
done
ok "collector: span $trace_id is one row in ClickHouse spans"

# Not --read-only: Next writes its runtime cache under /web/.next/cache (as in image_smoke.sh).
run "$WEB_IMAGE" -e HELIX_API_TOKEN -e ORCHESTRATOR_URL=http://127.0.0.1:8080
web=$CID
wait_http "dashboard GET /api/runs via the orchestrator" 200 -H "Host: localhost:3000" http://127.0.0.1:3000/api/runs

sleep "$IDLE_SECONDS"
for id in "${CIDS[@]}"; do
  [[ $(docker inspect -f '{{.State.Running}}' "$id") == true ]] || fail "container $id exited while idle"
done

for id in "${CIDS[@]}"; do
  out=$(logs "$id")
  for m in "${markers[@]}"; do
    [[ -z $m || $out != *"$m"* ]] || fail "a secret marker appeared in the logs of $(docker inspect -f '{{.Config.Image}}' "$id")"
  done
done
ok "no secret marker in any container log (${#markers[@]} markers, ${#CIDS[@]} containers)"

{
  echo "| image | size (MB) | idle memory after ${IDLE_SECONDS}s |"
  echo "|---|---|---|"
  for id in "$orch" "$coll" "$web"; do
    image=$(docker inspect -f '{{.Config.Image}}' "$id")
    bytes=$(docker image inspect -f '{{.Size}}' "$image")
    mem=$(docker stats --no-stream --format '{{.MemUsage}}' "$id")
    echo "| \`$image\` | $(awk -v b="$bytes" 'BEGIN { printf "%.1f", b / 1000000 }') | ${mem%% /*} |"
  done
} | tee -a "$REPORT"
ok "all checks passed"
