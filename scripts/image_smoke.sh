#!/usr/bin/env bash
# Smoke test for the helix-orchestrator, helix-collector and helix-web images
# (see infra/docker/README.md). Needs a Docker daemon and the images from `make images`.
# It never builds, pulls, tags, logs in or pushes, and it needs no services:
#   - every image: numeric non-root USER and the expected exec-form ENTRYPOINT;
#   - orchestrator: /app/migrations present, then the real /app/orchestrator entrypoint
#     fails fast without HELIX_API_TOKEN and again without Postgres (--network none);
#   - collector: the real /app/collector entrypoint fails fast without ClickHouse;
#   - web: the real entrypoint serves on a loopback-only published port, runs non-root,
#     and the Host guard answers 403 for non-loopback names (incl. the middleware-skip header).
# Overrides: IMAGE_TAG, ORCHESTRATOR_IMAGE, COLLECTOR_IMAGE, WEB_IMAGE, SMOKE_TIMEOUT (seconds
# per Go container), WEB_READY_TIMEOUT (seconds), DOCKER, CURL.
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
WEB_READY_TIMEOUT=${WEB_READY_TIMEOUT:-90}
WEB_NAME=helix-image-smoke-web-$$
HARDEN=(--network none --read-only --cap-drop ALL --security-opt no-new-privileges)

ok() { echo "ok: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
cleanup() { "$DOCKER" rm -f "$WEB_NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

if command -v timeout >/dev/null 2>&1; then
  bounded() { timeout "$SMOKE_TIMEOUT" "$@"; }
else
  bounded() { "$@"; }
fi

check_image() { # image expected-entrypoint-prefix
  local img=$1 want=$2 user entry
  user=$("$DOCKER" image inspect --format '{{.Config.User}}' "$img") ||
    fail "$img not found; run 'make images' first"
  [[ $user =~ ^[1-9][0-9]*:[1-9][0-9]*$ ]] ||
    fail "$img: image USER must be a numeric non-root uid:gid, got '$user'"
  entry=$("$DOCKER" image inspect --format '{{json .Config.Entrypoint}}' "$img")
  [[ $entry == "$want"* ]] || fail "$img: unexpected ENTRYPOINT $entry (want prefix $want)"
  ok "$img: USER $user, ENTRYPOINT $entry"
}

check_uid() { # image
  local uid
  uid=$("$DOCKER" run --rm "${HARDEN[@]}" --entrypoint id "$1" -u)
  [[ $uid =~ ^[1-9][0-9]*$ ]] || fail "$1: container user is uid '$uid', want non-root"
  ok "$1: runs as uid $uid"
}

expect_fail_fast() { # label needle docker-run-args...
  local label=$1 needle=$2 out rc
  shift 2
  set +e
  out=$(bounded "$DOCKER" run --rm "${HARDEN[@]}" "$@" 2>&1)
  rc=$?
  set -e
  [[ $rc -ne 124 ]] || fail "$label: still running after ${SMOKE_TIMEOUT}s, expected a fail-fast exit"
  [[ $rc -ne 0 ]] || fail "$label: exited 0 without its dependencies"
  grep -q "$needle" <<<"$out" || fail "$label: exit $rc but the log lacks '$needle': $out"
  ok "$label: exit $rc with '$needle'"
}

check_image "$ORCH" '["/app/orchestrator"]'
check_image "$COLL" '["/app/collector"]'
check_image "$WEB" '["node","node_modules/next/dist/bin/next","start"'

check_uid "$ORCH"
check_uid "$COLL"
"$DOCKER" run --rm "${HARDEN[@]}" --entrypoint ls "$ORCH" /app/migrations |
  grep -q '202606150001_initial_schema.up.sql' || fail "$ORCH: /app/migrations lacks the initial schema"
ok "$ORCH: /app/migrations present"

expect_fail_fast "orchestrator without HELIX_API_TOKEN" 'config error' "$ORCH"
expect_fail_fast "orchestrator without Postgres" 'migrations failed' \
  -e HELIX_API_TOKEN=smoke-not-a-secret "$ORCH"
expect_fail_fast "collector without ClickHouse" 'clickhouse connect failed' "$COLL"

web_fail() {
  "$DOCKER" logs "$WEB_NAME" 2>&1 | tail -n 20 >&2 || true
  fail "$@"
}

"$DOCKER" run -d --name "$WEB_NAME" --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1::3000 \
  -e HELIX_API_TOKEN=smoke-not-a-secret -e ORCHESTRATOR_URL=http://127.0.0.1:1 \
  "$WEB" >/dev/null

addrs=$("$DOCKER" port "$WEB_NAME" 3000/tcp)
[[ -n $addrs ]] || web_fail "$WEB: no published port for 3000/tcp"
while IFS= read -r addr; do
  [[ $addr == 127.0.0.1:* ]] || web_fail "$WEB: published on '$addr', not loopback only"
done <<<"$addrs"
port=${addrs%%$'\n'*}
port=${port##*:}
ok "$WEB: published on 127.0.0.1:$port only"

body=$(mktemp)
trap 'rm -f "$body"; cleanup' EXIT

http_code() { # host-header [extra-header]
  local args=(-s --max-time 5 -o "$body" -w '%{http_code}' -H "Host: $1")
  [[ -z ${2:-} ]] || args+=(-H "$2")
  "$CURL" "${args[@]}" "http://127.0.0.1:$port/" || true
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
code=$(http_code "evil.example:$port" 'x-middleware-subrequest: middleware:middleware:middleware:middleware:middleware')
[[ $code == 403 ]] || web_fail "$WEB: x-middleware-subrequest skipped the Host guard (got $code)"
ok "$WEB: x-middleware-subrequest does not skip the Host guard"

uid=$("$DOCKER" exec "$WEB_NAME" id -u)
[[ $uid =~ ^[1-9][0-9]*$ ]] || web_fail "$WEB: server runs as uid '$uid', want non-root"
ok "$WEB: server runs as uid $uid"

echo "image smoke checks passed"
