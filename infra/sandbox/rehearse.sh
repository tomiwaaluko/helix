#!/usr/bin/env bash
# SBX-02 local rehearsal of the read-only sandbox edge.
#
#   bash infra/sandbox/rehearse.sh           run, then tear the stack down
#   bash infra/sandbox/rehearse.sh --keep    run and leave the stack up for inspection
#   bash infra/sandbox/rehearse.sh --down    remove this project's containers, networks, volumes
#
# Needs Docker Desktop with Linux containers, Python 3.12 and bash. Nothing is published
# to the host, no host networking is used and no cloud or external endpoint is touched.
# Every compose call goes through verify.py compose, so the project name, file set and
# env file are identical for the static audit, the rehearsal and the teardown.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3.12}"
LOCAL="$HERE/.local"
ENV_FILE="${SANDBOX_ENV_FILE:-$LOCAL/sandbox.env}"
VERIFY=("$PY" "$HERE/verify.py")

KEEP=0
DOWN=0
for arg in "$@"; do
  case "$arg" in
    --keep) KEEP=1 ;;
    --down) DOWN=1 ;;
    *) echo "usage: rehearse.sh [--keep|--down]" >&2; exit 2 ;;
  esac
done

sbx() { "${VERIFY[@]}" compose --env-file "$ENV_FILE" -- "$@"; }

mkdir -p "$LOCAL"
[ -f "$ENV_FILE" ] || "${VERIFY[@]}" init-env --env-file "$ENV_FILE"

if [ "$DOWN" = 1 ]; then
  sbx down -v --remove-orphans
  exit 0
fi

"${VERIFY[@]}" static --env-file "$ENV_FILE"
"${VERIFY[@]}" preflight --env-file "$ENV_FILE"
"${VERIFY[@]}" host-ports --env-file "$ENV_FILE" --out "$LOCAL/host-ports.before.json"

cleanup() {
  local rc=$?
  if [ "$rc" != 0 ]; then
    echo "--- rehearsal failed (exit $rc); last sanitized logs ---" >&2
    sbx logs --no-color --tail 120 2>&1 | "${VERIFY[@]}" redact --env-file "$ENV_FILE" >&2 || true
  fi
  if [ "$KEEP" = 0 ]; then
    sbx down -v --remove-orphans || true
  else
    echo "stack kept; remove it with: bash infra/sandbox/rehearse.sh --down" >&2
  fi
  exit "$rc"
}
trap cleanup EXIT

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOG="$LOCAL/live-$STAMP.log"

sbx run --rm -T --no-deps tlsgen
sbx up -d --build --wait --wait-timeout 600
sbx exec -T edge nginx -t
sbx run --rm -T --no-deps verifier seed
"${VERIFY[@]}" host-audit --env-file "$ENV_FILE" --baseline "$LOCAL/host-ports.before.json" | tee "$LOG"
sbx run --rm -T --no-deps verifier live --phases main | tee -a "$LOG"
sbx stop orchestrator
sbx run --rm -T --no-deps verifier live --phases error-path | tee -a "$LOG"

grep '^EVIDENCE ' "$LOG" | sed 's/^EVIDENCE //' > "$LOCAL/evidence-$STAMP.jsonl"
echo "sanitized log: $LOG"
echo "evidence:      $LOCAL/evidence-$STAMP.jsonl"
