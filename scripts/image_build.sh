#!/usr/bin/env bash
# Builds one image from the git objects of one resolved commit, never from the working tree.
#
#   scripts/image_build.sh DOCKERFILE TARGET IMAGE ROOT...
#   scripts/image_build.sh infra/docker/Dockerfile.golang orchestrator helix-orchestrator:local \
#       go.mod go.sum cmd internal gen migrations
#
# HEAD is resolved once to a full commit ID. The build context is a temporary directory filled from
# `git archive <commit> -- <paths>` for the ROOT paths plus the Dockerfile and its sibling
# .dockerignore (both must exist in that commit). Because the bytes come from git objects, a tracked
# path that was replaced by a directory or symlink in the working tree, untracked or ignored files
# (a stray .env, data/, evals/), and uncommitted edits cannot reach the build. The result is checked
# before docker is called: every tree entry must be a regular blob (symlinks and submodules are
# refused), every archive member must be a regular file or directory with a safe name, and the
# extracted files must match the commit's blob IDs exactly, and the extracted directories must be
# exactly the parents of those files. Any mismatch stops the build.
# The ignore file still applies on top. Needs a Docker daemon with BuildKit for the build itself;
# DOCKER and GIT override the binaries. Commit first if the image must contain your edits.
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
GIT=${GIT:-git}
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
"$GIT" -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail "$repo is not a git checkout"
commit=$("$GIT" -C "$repo" rev-parse --verify --quiet 'HEAD^{commit}') ||
  fail "$repo has no commit to build from"
[[ $commit =~ ^[0-9a-f]{40,64}$ ]] || fail "unexpected commit ID '$commit'"

paths=("$dockerfile" "$dockerfile.dockerignore" "$@")
for p in "${paths[@]}"; do
  [[ -n $("$GIT" -C "$repo" ls-tree -r --name-only "$commit" -- "$p") ]] ||
    fail "'$p' is not in commit $commit (staged or untracked paths do not count)"
done

work=$(mktemp -d)
[[ -n $work && -d $work ]] || fail "could not create a work directory"
trap 'rm -rf -- "$work"' EXIT
snap=$work/ctx
mkdir "$snap"

"$GIT" -C "$repo" ls-tree -r -z --full-tree "$commit" -- "${paths[@]}" >"$work/tree.z"
tr '\0' '\n' <"$work/tree.z" >"$work/tree.txt"
[[ $(tr -cd '\0' <"$work/tree.z" | wc -c) -eq $(wc -l <"$work/tree.txt") ]] ||
  fail "a path in commit $commit contains a newline"
bad=$(grep -v -E $'^100(644|755) blob [0-9a-f]{40,64}\t' "$work/tree.txt" || true)
[[ -z $bad ]] ||
  fail "only regular files may be built (symlinks and submodules are refused): $bad"
bad=$(awk -F'\t' 'NF != 2' "$work/tree.txt")
[[ -z $bad ]] || fail "a path in commit $commit contains a tab: $bad"
sed -E $'s/^[0-9]+ blob ([0-9a-f]+)\t(.*)$/\\2\t\\1/' "$work/tree.txt" | LC_ALL=C sort >"$work/expected.txt"

# core.autocrlf would rewrite line endings in the archive; the blobs' bytes are what we verify.
"$GIT" -C "$repo" -c core.autocrlf=false -c core.eol=lf archive --format=tar "$commit" -- "${paths[@]}" >"$work/ctx.tar" ||
  fail "git archive failed for commit $commit"
types=$(tar -tvf "$work/ctx.tar") || fail "the archive is unreadable"
bad=$(awk '{ t = substr($1, 1, 1); if (t != "-" && t != "d") print }' <<<"$types")
[[ -z $bad ]] || fail "the archive has members that are not regular files or directories: $bad"
bad=$(tar -tf "$work/ctx.tar" | grep -E '(^/|(^|/)\.\.(/|$))' || true)
[[ -z $bad ]] || fail "the archive has unsafe member names: $bad"
tar -xf "$work/ctx.tar" -C "$snap" --no-same-owner || fail "could not extract the archive"
bad=$(find "$snap" ! -type f ! -type d | head -n 3)
[[ -z $bad ]] || fail "the snapshot holds non-regular files: $bad"

# Exact membership includes directories: only the parents of the commit's files may exist.
cut -f1 "$work/expected.txt" |
  awk -F/ '{ p = ""; for (i = 1; i < NF; i++) { p = (p == "" ? $i : p "/" $i); print p } }' |
  LC_ALL=C sort -u >"$work/expected_dirs.txt"
(cd "$snap" && find . -mindepth 1 -type d | sed 's|^\./||' | LC_ALL=C sort) >"$work/actual_dirs.txt"
cmp -s "$work/expected_dirs.txt" "$work/actual_dirs.txt" ||
  fail "the archive's directories are not exactly the parents of the commit's files: $(diff "$work/expected_dirs.txt" "$work/actual_dirs.txt" | grep '^[<>]' | head -n 5 | tr '\n' ' ')"

(cd "$snap" && find . -type f | sed 's|^\./||' | LC_ALL=C sort) >"$work/files.txt"
(cd "$snap" && "$GIT" hash-object --no-filters --stdin-paths <"$work/files.txt") >"$work/hashes.txt"
paste -d '\t' "$work/files.txt" "$work/hashes.txt" | LC_ALL=C sort >"$work/actual.txt"
cmp -s "$work/expected.txt" "$work/actual.txt" ||
  fail "the snapshot does not match the files and blobs of commit $commit"

dirty=$("$GIT" -C "$repo" status --porcelain -- "${paths[@]}" | wc -l | tr -d ' ')
[[ $dirty -eq 0 ]] ||
  echo "image_build: note: $dirty uncommitted or untracked path(s) under the build roots are NOT in the build; only commit $commit is" >&2
echo "image_build: $(wc -l <"$work/expected.txt" | tr -d ' ') files from commit $commit -> $image ($target)" >&2

cd "$snap"
export DOCKER_BUILDKIT=1
"$DOCKER" build -f "$dockerfile" --target "$target" -t "$image" .
