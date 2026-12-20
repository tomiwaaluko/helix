#!/usr/bin/env bash
# Smoke test for the helix-orchestrator, helix-collector and helix-web images
# (see infra/docker/README.md). Needs a Docker daemon and the images from `make images`.
# It never builds, pulls, tags, logs in or pushes (containers are created with --pull never),
# and it needs no services:
#   - every image: numeric non-root USER and the expected exec-form ENTRYPOINT;
#   - orchestrator: /app/migrations present, then the real /app/orchestrator entrypoint
#     fails fast without HELIX_API_TOKEN and again without Postgres (--network none);
#   - collector: the real /app/collector entrypoint fails fast without ClickHouse;
#   - web: the real entrypoint serves on a loopback-only published port, runs non-root, and the
#     Host guard answers 403 for non-loopback Host values (ordinary Host checks only).
#
# Safety: every docker call has a hard deadline (GNU `timeout -k`, required), Go containers get
# SMOKE_TIMEOUT seconds, and containers are created first so their IDs are known: the EXIT
# trap removes exactly the IDs this invocation created, never anything by name or pattern.
# Overrides: IMAGE_TAG, ORCHESTRATOR_IMAGE, COLLECTOR_IMAGE, WEB_IMAGE, SMOKE_TIMEOUT,
# CALL_TIMEOUT, KILL_GRACE, WEB_READY_TIMEOUT (seconds), DOCKER, CURL.
set -euo pipefail
# Git Bash on Windows would otherwise rewrite /app/... arguments into C:/Program Files/Git/app/...
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'

DOCKER=${DOCKER:-docker}
CURL=${CURL:-curl}
TAG=${IMAGE_TAG:-local}
ORCH=${ORCHESTRATOR_IMAGE:-helix-orchestrator:$TAG}
COLL=${COLLECTOR_IMAGE:-helix-collector:$TAG}
WEB=${WEB_IMAGE:-helix-web:$TAG}
SMOKE_TIMEOUT=${SMOKE_TIMEOUT:-60}
CALL_TIMEOUT=${CALL_TIMEOUT:-30}
KILL_GRACE=${KILL_GRACE:-5}
WEB_READY_TIMEOUT=${WEB_READY_TIMEOUT:-90}
HARDEN=(--network none --read-only --cap-drop ALL --security-opt no-new-privileges)

CIDS=()
body=""
CID=""
OUT=""
RC=0

ok() { echo "ok: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

dk() { timeout -k "$KILL_GRACE" "$CALL_TIMEOUT" "$DOCKER" "$@"; }

cleanup() {
  [[ -z $body ]] || rm -f -- "$body"
  local c
  for c in "${CIDS[@]:-}"; do
    [[ $c =~ ^[0-9a-f]{64}$ ]] && dk rm -f "$c" >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT

timeout -k 1 5 true >/dev/null 2>&1 ||
  fail "GNU timeout is required for the hard deadlines (install coreutils; Git Bash ships it)"

create_container() { # docker-create-args...; sets CID to the new, verified container ID
  local out
  out=$(dk create --pull never "$@") || fail "docker create failed: $out"
  [[ $out =~ ^[0-9a-f]{64}$ ]] || fail "docker create returned an unexpected ID '$out'"
  CID=$out
  CIDS+=("$CID")
}

discard_container() { # id
  local keep=() c
  dk rm -f "$1" >/dev/null 2>&1 || true
  for c in "${CIDS[@]:-}"; do [[ -z $c || $c == "$1" ]] || keep+=("$c"); done
  CIDS=("${keep[@]:-}")
}

run_attached() { # docker-create-args...; sets OUT and RC, then removes the container
  local id
  create_container "$@"
  id=$CID
  set +e
  OUT=$(timeout -k "$KILL_GRACE" "$SMOKE_TIMEOUT" "$DOCKER" start -a "$id" 2>&1)
  RC=$?
  set -e
  discard_container "$id"
}

check_image() { # image expected-entrypoint-prefix
  local img=$1 want=$2 user entry
  user=$(dk image inspect --format '{{.Config.User}}' "$img") ||
    fail "$img not found; run 'make images' first"
  [[ $user =~ ^[1-9][0-9]*:[1-9][0-9]*$ ]] ||
    fail "$img: image USER must be a numeric non-root uid:gid, got '$user'"
  entry=$(dk image inspect --format '{{json .Config.Entrypoint}}' "$img")
  [[ $entry == "$want"* ]] || fail "$img: unexpected ENTRYPOINT $entry (want prefix $want)"
  ok "$img: USER $user, ENTRYPOINT $entry"
}

check_uid() { # image
  run_attached "${HARDEN[@]}" --entrypoint id "$1" -u
  [[ $RC -ne 124 && $RC -ne 137 ]] || fail "$1: id hit the hard deadline (${SMOKE_TIMEOUT}s)"
  [[ $OUT =~ ^[1-9][0-9]*$ ]] || fail "$1: container user is uid '$OUT' (exit $RC), want non-root"
  ok "$1: runs as uid $OUT"
}

expect_fail_fast() { # label needle docker-create-args...
  local label=$1 needle=$2
  shift 2
  run_attached "${HARDEN[@]}" "$@"
  if [[ $RC -eq 124 || $RC -eq 137 ]]; then
    fail "$label: still running at the hard deadline (${SMOKE_TIMEOUT}s), expected a fail-fast exit"
  fi
  [[ $RC -ne 0 ]] || fail "$label: exited 0 without its dependencies"
  grep -q "$needle" <<<"$OUT" || fail "$label: exit $RC but the log lacks '$needle': $OUT"
  ok "$label: exit $RC with '$needle'"
}

check_image "$ORCH" '["/app/orchestrator"]'
check_image "$COLL" '["/app/collector"]'
check_image "$WEB" '["node","node_modules/next/dist/bin/next","start"'

check_uid "$ORCH"
check_uid "$COLL"
run_attached "${HARDEN[@]}" --entrypoint ls "$ORCH" /app/migrations
[[ $RC -eq 0 ]] && grep -q '202606150001_initial_schema.up.sql' <<<"$OUT" ||
  fail "$ORCH: /app/migrations lacks the initial schema (exit $RC)"
ok "$ORCH: /app/migrations present"

expect_fail_fast "orchestrator without HELIX_API_TOKEN" 'config error' "$ORCH"
expect_fail_fast "orchestrator without Postgres" 'migrations failed' \
  -e HELIX_API_TOKEN=smoke-not-a-secret "$ORCH"
expect_fail_fast "collector without ClickHouse" 'clickhouse connect failed' "$COLL"

create_container --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1::3000 \
  -e HELIX_API_TOKEN=smoke-not-a-secret -e ORCHESTRATOR_URL=http://127.0.0.1:1 \
  "$WEB"
WEB_CID=$CID
dk start "$WEB_CID" >/dev/null

web_fail() {
  dk logs "$WEB_CID" 2>&1 | tail -n 20 >&2 || true
  fail "$@"
}

addrs=$(dk port "$WEB_CID" 3000/tcp)
[[ -n $addrs ]] || web_fail "$WEB: no published port for 3000/tcp"
while IFS= read -r addr; do
  [[ $addr == 127.0.0.1:* ]] || web_fail "$WEB: published on '$addr', not loopback only"
done <<<"$addrs"
port=${addrs%%$'\n'*}
port=${port##*:}
ok "$WEB: published on 127.0.0.1:$port only"

body=$(mktemp)

# Connects straight to the published loopback port: -q (must be first) skips any curlrc and
# --noproxy keeps proxy variables from redirecting the request. Only the Host header varies.
http_code() { # host-header
  "$CURL" -q -s --noproxy '*' --connect-timeout 3 --max-time 5 -o "$body" -w '%{http_code}' \
    -H "Host: $1" "http://127.0.0.1:$port/" || true
}

deadline=$((SECONDS + WEB_READY_TIMEOUT))
until [[ $(http_code "localhost:$port") =~ ^(200|307|308)$ ]]; do
  ((SECONDS < deadline)) || web_fail "$WEB: not ready after ${WEB_READY_TIMEOUT}s"
  sleep 1
done
ok "$WEB: serves a loopback Host (localhost:$port)"

for host in "evil.example:$port" "192.168.1.20:$port"; do
  code=$(http_code "$host")
  [[ $code == 403 ]] || web_fail "$WEB: Host $host got $code, want 403 from the Host guard"
  grep -q 'untrusted host' "$body" || web_fail "$WEB: Host $host 403 lacks the Host-guard message"
  ok "$WEB: Host $host -> 403"
done

uid=$(dk exec "$WEB_CID" id -u)
[[ $uid =~ ^[1-9][0-9]*$ ]] || web_fail "$WEB: server runs as uid '$uid', want non-root"
ok "$WEB: server runs as uid $uid"

echo "image smoke checks passed"
