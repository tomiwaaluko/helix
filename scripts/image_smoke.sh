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
# SMOKE_TIMEOUT seconds; the four timing overrides must be positive integers (0 would disable
# the deadline). Containers are created first with a per-run ownership label. A removal first
# checks the container still carries this run's label, a failed removal keeps the ID for bounded
# retries at exit, a create whose reply was lost is found again by the label, and any container
# that survives is printed as UNRECOVERED with a non-zero exit. Nothing is removed by name.
# Overrides: IMAGE_TAG, ORCHESTRATOR_IMAGE, COLLECTOR_IMAGE, WEB_IMAGE, SMOKE_TIMEOUT,
# CALL_TIMEOUT, KILL_GRACE, WEB_READY_TIMEOUT (seconds), DOCKER, CURL, TIMEOUT_CMD.
set -euo pipefail
# Git Bash on Windows would otherwise rewrite /app/... arguments into C:/Program Files/Git/app/...
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'

DOCKER=${DOCKER:-docker}
CURL=${CURL:-curl}
TIMEOUT_CMD=${TIMEOUT_CMD:-timeout}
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
REFUSED=()
GONE=()
ADOPTED=0
AMBIGUOUS=0
CID=""
OUT=""
RC=0
LABEL_KEY=io.helix.image-smoke
CLEANUP_ATTEMPTS=3

ok() { echo "ok: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

# A zero (or malformed) value would silently disable GNU timeout's deadline or kill grace.
for v in SMOKE_TIMEOUT CALL_TIMEOUT KILL_GRACE WEB_READY_TIMEOUT; do
  [[ ${!v} =~ ^[1-9][0-9]*$ ]] ||
    fail "$v must be a positive integer number of seconds (0 disables the deadline), got '${!v}'"
done

"$TIMEOUT_CMD" -k 1 5 true >/dev/null 2>&1 ||
  fail "GNU timeout is required for the hard deadlines (install coreutils; Git Bash ships it)"

# Every container this run creates carries this label, so a create whose reply was lost can be
# found again and a removal can prove ownership first.
RUN_ID=$(od -An -N8 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || true)
[[ $RUN_ID =~ ^[0-9a-f]{16}$ ]] || RUN_ID=$(printf '%08x%08x' "$$" "$((RANDOM * 32768 + RANDOM))")
OWNER="$LABEL_KEY=$RUN_ID"
echo "run id: $RUN_ID (containers carry label $OWNER)"

dk() { "$TIMEOUT_CMD" -k "$KILL_GRACE" "$CALL_TIMEOUT" "$DOCKER" "$@"; }

contains() { # needle haystack...
  local n=$1 x
  shift
  for x in "$@"; do [[ $x == "$n" ]] && return 0; done
  return 1
}

# Returns 0 when the container is removed or already gone, 1 when removal failed (keep the ID and
# retry), 2 when the container exists but does not carry this run's label (never touch it).
remove_owned() { # id
  local id=$1 found
  found=$(dk ps -a -q --no-trunc --filter "id=$id" --filter "label=$OWNER") || return 1
  if [[ $found != "$id" ]]; then
    found=$(dk ps -a -q --no-trunc --filter "id=$id") || return 1
    [[ -n $found ]] || return 0
    return 2
  fi
  dk rm -f "$id" >/dev/null 2>&1 || return 1
}

forget() { # id: drop it from CIDS
  local keep=() c
  for c in "${CIDS[@]:-}"; do [[ -z $c || $c == "$1" ]] || keep+=("$c"); done
  CIDS=("${keep[@]:-}")
}

# Lists the containers carrying this run's label. A failure is reported to the caller, never hidden:
# an unlistable daemon means ownership of a lost create cannot be confirmed.
OWNED_IDS=""
list_owned() {
  local out
  out=$(dk ps -a -q --no-trunc --filter "label=$OWNER" 2>/dev/null) || return 1
  OWNED_IDS=$out
}

# Adopts listed containers this run does not already track (a lost create reply, a timeout, or a
# container that only became visible later). Removal still verifies the label per ID.
adopt_listed() {
  local id
  for id in $OWNED_IDS; do
    [[ $id =~ ^[0-9a-f]{64}$ ]] || continue
    contains "$id" "${CIDS[@]:-}" "${REFUSED[@]:-}" "${GONE[@]:-}" && continue
    CIDS+=("$id")
    ADOPTED=$((ADOPTED + 1))
  done
}

try_remove() { # id; keeps the ID in CIDS unless it is gone, moves it to REFUSED on a mismatch
  local rc=0
  remove_owned "$1" || rc=$?
  case $rc in
    0) forget "$1"; GONE+=("$1") ;;
    2) forget "$1"; REFUSED+=("$1") ;;
  esac
  return $rc
}

# Bounded to CLEANUP_ATTEMPTS rounds of: list by run label (a failed listing is retried and counted),
# adopt, then verify-and-remove every tracked ID. After a create whose outcome is unknown the rounds
# keep polling until the container shows up, since it may become visible late. Anything that is
# still unconfirmed or unremovable afterwards is printed and turns the exit status non-zero.
cleanup() {
  local rc=$? round id pending listed=0 left=() unconfirmed=""
  trap - EXIT
  for ((round = 1; round <= CLEANUP_ATTEMPTS; round++)); do
    if list_owned; then
      listed=1
      adopt_listed
    fi
    pending=("${CIDS[@]:-}")
    for id in "${pending[@]}"; do
      [[ -z $id ]] || try_remove "$id" || true
    done
    if [[ -z ${CIDS[*]:-} && $listed -eq 1 && ( $AMBIGUOUS -eq 0 || $ADOPTED -gt 0 ) ]]; then
      break
    fi
    ((round == CLEANUP_ATTEMPTS)) || sleep 1
  done
  for id in "${CIDS[@]:-}"; do
    [[ -z $id ]] || left+=("$id")
  done
  for id in "${left[@]:-}"; do
    [[ -z $id ]] ||
      echo "UNRECOVERED: container $id (label $OWNER) still exists after $CLEANUP_ATTEMPTS bounded removal attempts; run: docker rm -f $id" >&2
  done
  for id in "${REFUSED[@]:-}"; do
    [[ -z $id ]] ||
      echo "UNRECOVERED: refused to remove container $id: it exists but is not owned by this run (label $OWNER); left untouched" >&2
  done
  if [[ $listed -eq 0 ]]; then
    unconfirmed="listing containers by label failed in all $CLEANUP_ATTEMPTS bounded attempts"
  elif [[ $AMBIGUOUS -eq 1 && $ADOPTED -eq 0 ]]; then
    unconfirmed="a docker create ended without a usable reply and $CLEANUP_ATTEMPTS bounded listings found no container with the label"
  fi
  if [[ -n $unconfirmed ]]; then
    echo "UNCONFIRMED: $unconfirmed, so a container from this run may remain; check: docker ps -a --filter label=$OWNER" >&2
  fi
  if [[ $rc -eq 0 && (-n ${left[*]:-} || -n ${REFUSED[*]:-} || -n $unconfirmed) ]]; then
    rc=1
  fi
  exit "$rc"
}
trap cleanup EXIT

create_container() { # docker-create-args...; sets CID to the new, verified container ID
  local out had_ambiguous=$AMBIGUOUS
  AMBIGUOUS=1 # a failed or unreadable create may still have made the container
  out=$(dk create --pull never --label "$OWNER" "$@") || fail "docker create failed: $out"
  [[ $out =~ ^[0-9a-f]{64}$ ]] || fail "docker create returned an unexpected ID '$out'"
  AMBIGUOUS=$had_ambiguous
  CID=$out
  CIDS+=("$CID")
}

discard_container() { # id; a failed removal keeps the ID so the exit trap retries it
  local rc=0
  try_remove "$1" || rc=$?
  case $rc in
    1) echo "warning: could not remove container $1 yet; will retry on exit" >&2 ;;
    2) echo "warning: refusing to remove container $1: not owned by this run" >&2 ;;
  esac
}

run_attached() { # docker-create-args...; sets OUT and RC, then removes the container
  local id
  create_container "$@"
  id=$CID
  set +e
  OUT=$("$TIMEOUT_CMD" -k "$KILL_GRACE" "$SMOKE_TIMEOUT" "$DOCKER" start -a "$id" 2>&1)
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

# Connects straight to the published loopback port: -q (must be first) skips any curlrc and
# --noproxy keeps proxy variables from redirecting the request. Only the Host header varies.
http_response() { # host-header
  "$CURL" -q -s --noproxy '*' --connect-timeout 3 --max-time 5 -w '%{http_code}' \
    -H "Host: $1" "http://127.0.0.1:$port/" || true
}

deadline=$((SECONDS + WEB_READY_TIMEOUT))
until response=$(http_response "localhost:$port") && [[ ${response: -3} =~ ^(200|307|308)$ ]]; do
  ((SECONDS < deadline)) || web_fail "$WEB: not ready after ${WEB_READY_TIMEOUT}s"
  sleep 1
done
ok "$WEB: serves a loopback Host (localhost:$port)"

for host in "evil.example:$port" "192.168.1.20:$port"; do
  response=$(http_response "$host")
  code=${response: -3}
  [[ $code == 403 ]] || web_fail "$WEB: Host $host got $code, want 403 from the Host guard"
  grep -q 'untrusted host' <<< "${response:0:-3}" || web_fail "$WEB: Host $host 403 lacks the Host-guard message"
  ok "$WEB: Host $host -> 403"
done

uid=$(dk exec "$WEB_CID" id -u)
[[ $uid =~ ^[1-9][0-9]*$ ]] || web_fail "$WEB: server runs as uid '$uid', want non-root"
ok "$WEB: server runs as uid $uid"

echo "image smoke checks passed"
