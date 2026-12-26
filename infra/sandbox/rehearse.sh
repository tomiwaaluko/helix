#!/usr/bin/env bash
# SBX-02 local rehearsal of the read-only sandbox edge.
#
#   bash infra/sandbox/rehearse.sh                 run, then remove this run's resources
#   bash infra/sandbox/rehearse.sh --keep          run and leave the stack up for inspection
#   bash infra/sandbox/rehearse.sh --down [--run ID]
#                                                  remove the resources of a finished, kept or
#                                                  crashed run; the Python side refuses unless it
#                                                  finds the owning process gone
#   bash infra/sandbox/rehearse.sh --local-images  no build and no pull, for any compose call; the
#                                                  images must already exist locally
#   bash infra/sandbox/rehearse.sh --pack NAME --pack-commit SHA
#                                                  restore the demo pack NAME once into a fresh
#                                                  stack. SHA is the full id of the reviewed commit
#                                                  whose tree the pack must equal byte for byte.
#                                                  Implies --local-images.
#   bash infra/sandbox/rehearse.sh --canary        also start the synthetic canary worker
#                                                  (SBX-04) and check one labelled canary run
#                                                  end to end; smoke runs only, never a pack
#
# Needs Docker Desktop with Linux containers, Python 3.12 and bash. Nothing is published
# to the host, no host networking is used and no cloud or external endpoint is touched.
#
# Ownership: `run-acquire` takes an exclusive lock, pins one local Docker endpoint and
# creates this run's private env file and unique compose project. Every later compose
# call goes through `verify.py compose` for that run, and cleanup (the exit trap and
# --down alike) runs `run-cleanup`, which only ever touches the run it was given and
# reports any failure. The trap is armed only after the lock is held, so a refused second
# run can never clean up the first.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3.12}"
LOCAL="$HERE/.local"
VERIFY=("$PY" "$HERE/verify.py")

KEEP=0
DOWN=0
RUN_ARG=""
LOCAL_IMAGES=0
PACK=""
PACK_COMMIT=""
CANARY=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --keep) KEEP=1 ;;
    --down) DOWN=1 ;;
    --run) shift; RUN_ARG="${1:-}" ;;
    --local-images) LOCAL_IMAGES=1 ;;
    --pack) shift; PACK="${1:-}" ;;
    --pack-commit) shift; PACK_COMMIT="${1:-}" ;;
    --canary) CANARY=1 ;;
    *)
      echo "usage: rehearse.sh [--keep | --down [--run ID]] [--local-images]"            "[--pack NAME --pack-commit SHA] [--canary]" >&2
      exit 2
      ;;
  esac
  shift
done
if [ -n "$PACK" ] || [ -n "$PACK_COMMIT" ]; then
  if [ -z "$PACK" ] || [ -z "$PACK_COMMIT" ]; then
    echo "--pack and --pack-commit go together: name the reviewed commit to trust" >&2
    exit 2
  fi
  LOCAL_IMAGES=1
fi
if [ "$CANARY" = 1 ] && [ -n "$PACK" ]; then
  echo "--canary runs only on the smoke stack: a pack restore must stay exactly as restored" >&2
  exit 2
fi

if [ "$DOWN" = 1 ]; then
  HOLDER="$("${VERIFY[@]}" run-status --field run_id)"
  if [ -z "$HOLDER" ]; then
    echo "no sandbox run holds the lock; nothing to remove"
    exit 0
  fi
  if [ -n "$RUN_ARG" ] && [ "$RUN_ARG" != "$HOLDER" ]; then
    echo "run $RUN_ARG does not hold the sandbox lock (holder: $HOLDER); refusing" >&2
    exit 4
  fi
  "${VERIFY[@]}" run-cleanup --run "$HOLDER" --recover
  exit $?
fi

"${VERIFY[@]}" static

# On Git Bash the shell's own pid is an MSYS pid that Windows cannot look up. ownerpid.sh
# maps it through /proc/<pid>/winpid and fails closed when that is impossible.
. "$HERE/ownerpid.sh"
if ! OWNER_INFO="$(sandbox_owner_pid "$(uname -s)" "/proc/$$/winpid" "$$")"; then
  echo "cannot establish a pid the sandbox can track for this shell; refusing to start" >&2
  exit 5
fi
read -r PID_KIND OWNER_PID <<< "$OWNER_INFO"
ACQUIRE=(run-acquire --owner-pid "$OWNER_PID" --pid-kind "$PID_KIND" --shell)
[ "$LOCAL_IMAGES" = 1 ] && ACQUIRE+=(--local-images)
[ -n "$PACK" ] && ACQUIRE+=(--pack "$PACK" --pack-commit "$PACK_COMMIT")
ACQUIRED="$("${VERIFY[@]}" "${ACQUIRE[@]}")"
eval "$ACQUIRED"
RUN_DIR="$(dirname "$ENV_FILE")"

sbx() { "${VERIFY[@]}" compose --env-file "$ENV_FILE" -- "$@"; }

cleanup() {
  local rc=$?
  trap - EXIT
  if [ "$rc" != 0 ]; then
    echo "--- rehearsal failed (exit $rc); last sanitized logs ---" >&2
    sbx logs --no-color --tail 120 2>&1 | "${VERIFY[@]}" redact --env-file "$ENV_FILE" >&2 || true
  fi
  if [ "$KEEP" = 1 ]; then
    echo "stack kept for run $RUN_ID; remove it with: bash infra/sandbox/rehearse.sh --down" >&2
  elif ! "${VERIFY[@]}" run-cleanup --run "$RUN_ID" --token "$RUN_TOKEN"; then
    echo "CLEANUP FAILED for run $RUN_ID: resources may remain; the sandbox lock is kept." >&2
    echo "Inspect them, then run: bash infra/sandbox/rehearse.sh --down" >&2
    [ "$rc" = 0 ] && rc=3
  fi
  exit "$rc"
}
trap cleanup EXIT

mkdir -p "$LOCAL/logs"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOG="$LOCAL/logs/live-$RUN_ID-$STAMP.log"

"${VERIFY[@]}" preflight --env-file "$ENV_FILE"
"${VERIFY[@]}" host-ports --env-file "$ENV_FILE" --out "$RUN_DIR/host-ports.before.json"
if [ "$LOCAL_IMAGES" = 1 ]; then
  "${VERIFY[@]}" image-check --env-file "$ENV_FILE" | tee "$LOG"
fi
if [ -n "$PACK" ]; then
  "${VERIFY[@]}" fresh-target --env-file "$ENV_FILE" | tee -a "$LOG"
fi

sbx run --rm -T --no-deps tlsgen
if [ "$LOCAL_IMAGES" = 1 ]; then
  UP=(up -d --no-build --pull never --wait --wait-timeout 600)
else
  sbx build verifier
  UP=(up -d --build --wait --wait-timeout 600)
fi
sbx "${UP[@]}"
sbx exec -T edge nginx -t
if [ -n "$PACK" ]; then
  "${VERIFY[@]}" fresh-volumes --env-file "$ENV_FILE" | tee -a "$LOG"
  # One restore per stack: `verify.py compose` itself refuses a second seed call for this run.
fi
sbx run --rm -T --no-deps verifier seed | tee -a "$LOG"
"${VERIFY[@]}" host-audit --env-file "$ENV_FILE" --baseline "$RUN_DIR/host-ports.before.json" | tee -a "$LOG"
sbx run --rm -T --no-deps verifier live --phases main | tee -a "$LOG"
if [ "$CANARY" = 1 ]; then
  # The same up as the stack's (no build and no pull in a local-images run), canary profile on.
  sbx --profile canary "${UP[@]}"
  sbx run --rm -T --no-deps verifier live --phases canary | tee -a "$LOG"
  sbx stop canary
fi
sbx stop orchestrator
sbx run --rm -T --no-deps verifier live --phases error-path | tee -a "$LOG"

grep '^EVIDENCE ' "$LOG" | sed 's/^EVIDENCE //' > "$LOCAL/logs/evidence-$RUN_ID-$STAMP.jsonl"
echo "sanitized log: $LOG"
echo "evidence:      $LOCAL/logs/evidence-$RUN_ID-$STAMP.jsonl"
