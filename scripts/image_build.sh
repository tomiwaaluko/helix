#!/usr/bin/env bash
# Builds one image from a snapshot of git-tracked files, never from the live checkout.
#
#   scripts/image_build.sh DOCKERFILE TARGET IMAGE ROOT...
#   scripts/image_build.sh infra/docker/Dockerfile.go orchestrator helix-orchestrator:local \
#       go.mod go.sum cmd internal gen migrations
#
# The snapshot holds the tracked files under the ROOT paths plus the Dockerfile and its sibling
# .dockerignore (both must be tracked), copied with their current working-tree content, into a
# temporary directory that is the build context. Untracked and git-ignored files (a stray .env,
# scratch files, data/, evals/) cannot reach the build whatever the ignore rules say, and the
# ignore file still applies on top. Any problem (not a git checkout, an empty ROOT, a tracked
# file missing from disk, a submodule, a missing ignore file) stops before docker is called.
# Needs a Docker daemon with BuildKit for the build itself; DOCKER overrides the binary.
set -euo pipefail

fail() { echo "image_build: $*" >&2; exit 1; }

[[ $# -ge 4 ]] || { echo "usage: image_build.sh DOCKERFILE TARGET IMAGE ROOT..." >&2; exit 2; }
dockerfile=$1 target=$2 image=$3
shift 3
[[ $dockerfile =~ ^infra/docker/Dockerfile\.[a-z]+$ ]] ||
  fail "DOCKERFILE must look like infra/docker/Dockerfile.<name>, got '$dockerfile'"
for root in "$@"; do
  [[ $root != /* && $root != *..* ]] || fail "ROOT must be a relative path inside the repo: $root"
done

DOCKER=${DOCKER:-docker}
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail "$repo is not a git checkout"

paths=("$dockerfile" "$dockerfile.dockerignore" "$@")
for p in "${paths[@]}"; do
  [[ -n $(git -C "$repo" ls-files --cached -- "$p") ]] ||
    fail "'$p' has no tracked files (an untracked .dockerignore or Dockerfile does not count)"
done
if git -C "$repo" ls-files -s -- "${paths[@]}" | grep -q '^160000 '; then
  fail "submodules are not supported in an image context"
fi

snap=$(mktemp -d)
[[ -n $snap && -d $snap ]] || fail "could not create a snapshot directory"
trap 'rm -rf -- "$snap"' EXIT

git -C "$repo" ls-files -z --cached -- "${paths[@]}" |
  tar -C "$repo" --null -T - -cf - |
  tar -C "$snap" -xf - || fail "could not copy the tracked files (is one deleted from disk?)"

[[ -f $snap/$dockerfile && -f $snap/$dockerfile.dockerignore ]] ||
  fail "snapshot lacks $dockerfile or $dockerfile.dockerignore"

head=$(git -C "$repo" rev-parse --short HEAD 2>/dev/null || echo none)
count=$(find "$snap" -type f | wc -l | tr -d ' ')
dirty=clean
[[ -z $(git -C "$repo" status --porcelain --untracked-files=no -- "${paths[@]}") ]] || dirty="with uncommitted edits"
echo "image_build: $count tracked files from $head ($dirty) -> $image ($target)" >&2

cd "$snap"
export DOCKER_BUILDKIT=1
"$DOCKER" build -f "$dockerfile" --target "$target" -t "$image" .
