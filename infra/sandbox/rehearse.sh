#!/usr/bin/env bash
# SBX-02 local rehearsal of the read-only sandbox edge.
#
#   bash infra/sandbox/rehearse.sh                 run, then remove this run's resources
#   bash infra/sandbox/rehearse.sh --keep          run and leave the stack up for inspection
#   bash infra/sandbox/rehearse.sh --down [--run ID]
#                                                  remove the resources of a finished, kept or
#                                                  crashed run; the Python side refuses unless it
#                                                  finds the owning process gone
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
while [ "$#" -gt 0 ]; do
  case "$1" in
    --keep) KEEP=1 ;;
    --down) DOWN=1 ;;
    --run) shift; RUN_ARG="${1:-}" ;;
    *) echo "usage: rehearse.sh [--keep | --down [--run ID]]" >&2; exit 2 ;;
  esac
  shift
done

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

# On Git Bash $$ is an MSYS pid; the Windows pid is what the Python side can look up.
OWNER_PID="$(cat "/proc/$$/winpid" 2>/dev/null || echo "$$")"
ACQUIRED="$("${VERIFY[@]}" run-acquire --owner-pid "$OWNER_PID" --shell)"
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

sbx run --rm -T --no-deps tlsgen
sbx build verifier
sbx up -d --build --wait --wait-timeout 600
sbx exec -T edge nginx -t
sbx run --rm -T --no-deps verifier seed
"${VERIFY[@]}" host-audit --env-file "$ENV_FILE" --baseline "$RUN_DIR/host-ports.before.json" | tee "$LOG"
sbx run --rm -T --no-deps verifier live --phases main | tee -a "$LOG"
sbx stop orchestrator
sbx run --rm -T --no-deps verifier live --phases error-path | tee -a "$LOG"

grep '^EVIDENCE ' "$LOG" | sed 's/^EVIDENCE //' > "$LOCAL/logs/evidence-$RUN_ID-$STAMP.jsonl"
echo "sanitized log: $LOG"
echo "evidence:      $LOCAL/logs/evidence-$RUN_ID-$STAMP.jsonl"
