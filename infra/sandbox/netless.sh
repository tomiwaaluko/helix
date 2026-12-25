#!/usr/bin/env bash
# Run a Python command for the SBX-03 pack generator in a fresh network-denied process.
#
#   bash infra/sandbox/netless.sh pytest infra/sandbox/test_packgen.py -q
#   bash infra/sandbox/netless.sh packgen.py replay --pack infra/sandbox/packs/demo-v1
#
# The child lives in its own, empty network namespace (`unshare --net`): it has no interface
# but loopback and no route, so nothing it runs can reach a provider, whatever it imports. The
# isolation is verified from local files by packgen (no packet is ever sent), and the
# environment is cleared, so no key, endpoint or holdout flag can leak in. On a host without
# Linux namespaces this exits 3: there is no fallback.
#
# Needs a Python 3.12 environment holding the worker's public dependencies (qdrant-client,
# rank-bm25, aiosqlite, httpx, pytest). Point HELIX_PACKGEN_PYTHON at it; the default is
# ~/.cache/helix-sbx03/venv/bin/python (see infra/sandbox/README.md for how it is staged).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
PY="${HELIX_PACKGEN_PYTHON:-$HOME/.cache/helix-sbx03/venv/bin/python}"

if [ "$(uname -s)" != "Linux" ]; then
  echo "netless.sh needs Linux or WSL (network namespaces); there is no fallback" >&2
  exit 3
fi
if ! command -v unshare >/dev/null 2>&1; then
  echo "netless.sh needs unshare; there is no fallback" >&2
  exit 3
fi
if [ ! -x "$PY" ]; then
  echo "no worker Python environment at $PY; stage it (see infra/sandbox/README.md)" >&2
  exit 3
fi
if [ "$#" -lt 1 ]; then
  echo "usage: netless.sh (pytest ARGS... | SCRIPT.py ARGS...)" >&2
  exit 2
fi

if [ "$1" = "pytest" ]; then
  shift
  ARGS=(-m pytest -p no:cacheprovider "$@")
else
  SCRIPT="$1"
  shift
  case "$SCRIPT" in /*) ;; *) SCRIPT="$HERE/$SCRIPT" ;; esac
  ARGS=("$SCRIPT" "$@")
fi

exec unshare --net --map-root-user -- bash -c '
  tmp="$(mktemp -d)"
  trap "rm -rf \"$tmp\"" EXIT
  env -i PATH=/usr/bin:/bin HOME="$tmp" TMPDIR="$tmp" \
    PYTHONPATH="$0/worker:$1" PYTHONDONTWRITEBYTECODE=1 HELIX_PACKGEN_NETLESS=1 \
    ${HELIX_PACKGEN_REQUIRED:+HELIX_PACKGEN_REQUIRED=$HELIX_PACKGEN_REQUIRED} \
    "$2" "${@:3}"
' "$ROOT" "$HERE" "$PY" "${ARGS[@]}"
