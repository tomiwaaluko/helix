"""Offline regressions for scripts/image_build.sh: builds start from one commit's git objects."""

import io
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import dockerignore
import gitbash
import pytest

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
SCRIPT = ROOT / "scripts" / "image_build.sh"
BASH = gitbash.find_bash()
GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(
    BASH is None or GIT is None,
    reason="needs git and a POSIX bash (on Windows Git Bash; set HELIX_GIT_BASH to override)",
)

FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_CALLS"
if [ "$1" = build ]; then
  here=$(cygpath -w "$(pwd)" 2>/dev/null || pwd)
  {
    echo "args: $*"
    echo "pwd: $here"
    echo "buildkit: ${DOCKER_BUILDKIT-}"
    echo "gomod: $(cat go.mod 2>/dev/null)"
    echo "handler: $(cat internal/api/handler.go 2>/dev/null)"
    echo "files:"
    find . -type f | sort | sed 's|^\./||'
  } > "$FAKE_BUILD_LOG"
fi
exit "${FAKE_BUILD_EXIT:-0}"
"""

# Delegates to the real git, except that `git -C <repo> archive` can be made to emit a prepared tar.
FAKE_GIT = r"""#!/usr/bin/env bash
if [ -n "${FAKE_ARCHIVE:-}" ]; then
  for a in "$@"; do
    [ "$a" = -- ] && break
    if [ "$a" = archive ]; then cat "$FAKE_ARCHIVE"; exit 0; fi
  done
fi
exec "$REAL_GIT" "$@"
"""

GO_ROOTS = ["go.mod", "go.sum", "cmd", "internal", "gen", "migrations"]
GO_FILES = [
    "go.mod",
    "go.sum",
    "cmd/orchestrator/main.go",
    "internal/api/handler.go",
    "gen/go/types.pb.go",
    "migrations/001_init.up.sql",
    "infra/docker/Dockerfile.golang",
    "infra/docker/Dockerfile.golang.dockerignore",
]
GO_ARGS = ["infra/docker/Dockerfile.golang", "orchestrator", "helix-orchestrator:test", *GO_ROOTS]


def git(cwd: Path, *argv: str) -> str:
    return subprocess.run(
        [
            GIT,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *argv,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def make_repo(tmp_path: Path, skip: tuple[str, ...] = ()) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "scripts" / "image_build.sh")
    files = {
        "go.mod": "module tracked\n",
        "go.sum": "",
        "cmd/orchestrator/main.go": "package main\n",
        "internal/api/handler.go": "package api\n",
        "gen/go/types.pb.go": "package gen\n",
        "migrations/001_init.up.sql": "select 1;\n",
        "web/package.json": "{}\n",
        "evals/datasets/synthetic_split.jsonl": "{}\n",
        "data/tracked_but_unrelated.bin": "x",
        "infra/docker/Dockerfile.golang": "FROM scratch\n",
        "infra/docker/Dockerfile.golang.dockerignore": "*\n",
        "infra/docker/Dockerfile.web": "FROM scratch\n",
        ".gitignore": "local.cfg\n",
    }
    for rel, body in files.items():
        if rel in skip:
            continue
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, newline="\n")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "fixture")
    return repo


def add_strays(repo: Path) -> None:
    for rel in (
        "cmd/orchestrator/stray_scratch.txt",
        "cmd/orchestrator/.env",
        "internal/api/notes.txt",
        "migrations/.env.local",
        "web/.env.local",
        "local.cfg",
        "scratch_at_root.txt",
    ):
        (repo / rel).write_text("not tracked")


def run_build(
    tmp_path: Path, repo: Path, argv: list[str], shim_git: bool = False, **extra: str
) -> tuple[subprocess.CompletedProcess, Path, list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "docker").write_text(FAKE_DOCKER, newline="\n")
    (bindir / "docker").chmod(0o755)
    if shim_git:
        (bindir / "git").write_text(FAKE_GIT, newline="\n")
        (bindir / "git").chmod(0o755)
    calls = tmp_path / "calls.log"
    build_log = tmp_path / "build.log"
    calls.write_text("")
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "DOCKER": (bindir / "docker").as_posix(),
        "REAL_GIT": Path(GIT).as_posix(),
        "GIT": (bindir / "git").as_posix() if shim_git else Path(GIT).as_posix(),
        "FAKE_CALLS": calls.as_posix(),
        "FAKE_BUILD_LOG": build_log.as_posix(),
        **extra,
    }
    env.pop("DOCKER_BUILDKIT", None)
    proc = subprocess.run(
        [BASH, (repo / "scripts" / "image_build.sh").as_posix(), *argv],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc, build_log, calls.read_text().splitlines()


def parse_log(path: Path) -> dict:
    head, _, files = path.read_text().partition("files:\n")
    fields = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
    fields["files"] = [f for f in files.splitlines() if f]
    return fields


def assert_refused(proc, calls, *needles: str):
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert calls == [], "docker must not be called"
    for n in needles:
        assert n in proc.stderr, proc.stderr


def test_untracked_and_ignored_files_never_reach_the_build(tmp_path):
    repo = make_repo(tmp_path)
    add_strays(repo)
    proc, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert sorted(parse_log(log)["files"]) == sorted(GO_FILES)


def test_tracked_files_outside_the_requested_roots_are_not_copied(tmp_path):
    repo = make_repo(tmp_path)
    _, log, _ = run_build(tmp_path, repo, GO_ARGS)
    files = parse_log(log)["files"]
    assert not [f for f in files if f.startswith(("evals/", "data/", "web/", "scripts/"))]
    assert "infra/docker/Dockerfile.web" not in files


def test_builds_inside_a_temporary_snapshot_that_is_removed_afterwards(tmp_path):
    repo = make_repo(tmp_path)
    _, log, _ = run_build(tmp_path, repo, GO_ARGS)
    snap = Path(parse_log(log)["pwd"])
    assert snap.resolve() != repo.resolve()
    assert repo.resolve() not in snap.resolve().parents
    assert not snap.exists(), "snapshot must be cleaned up"
    assert not snap.parent.exists(), "the whole temporary work directory must be removed"


def test_build_command_uses_buildkit_relative_paths_and_the_snapshot_as_context(tmp_path):
    repo = make_repo(tmp_path)
    _, log, calls = run_build(tmp_path, repo, GO_ARGS)
    fields = parse_log(log)
    assert fields["buildkit"] == "1"
    assert fields["args"] == (
        "build -f infra/docker/Dockerfile.golang --target orchestrator -t helix-orchestrator:test ."
    )
    assert len([c for c in calls if c.startswith("docker")]) == 1


def test_the_exact_commit_is_resolved_once_and_reported(tmp_path):
    repo = make_repo(tmp_path)
    head = git(repo, "rev-parse", "HEAD")
    proc, _, _ = run_build(tmp_path, repo, GO_ARGS)
    assert f"commit {head}" in proc.stderr


def test_build_uses_the_committed_content_not_working_tree_edits(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "go.mod").write_text("module edited\n", newline="\n")
    proc, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert parse_log(log)["gomod"] == "module tracked"
    assert "NOT in the build" in proc.stderr


def test_staged_but_uncommitted_edits_are_not_built_either(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "go.mod").write_text("module staged\n", newline="\n")
    git(repo, "add", "go.mod")
    _, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert parse_log(log)["gomod"] == "module tracked"


def test_a_tracked_file_replaced_by_a_directory_cannot_pull_in_untracked_files(tmp_path):
    repo = make_repo(tmp_path)
    handler = repo / "internal" / "api" / "handler.go"
    handler.unlink()
    handler.mkdir()
    (handler / "smuggled_secret.txt").write_text("token=1")
    (handler / ".env").write_text("token=2")
    proc, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    fields = parse_log(log)
    assert sorted(fields["files"]) == sorted(GO_FILES)
    assert fields["handler"] == "package api"


def test_a_symlinked_parent_directory_cannot_redirect_the_copy(tmp_path):
    repo = make_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "handler.go").write_text("package evil\n")
    shutil.rmtree(repo / "internal" / "api")
    try:
        os.symlink(outside, repo / "internal" / "api", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted on this host")
    _, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert parse_log(log)["handler"] == "package api"


def test_core_autocrlf_cannot_change_the_bytes_that_are_built(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "config", "core.autocrlf", "true")
    proc, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert sorted(parse_log(log)["files"]) == sorted(GO_FILES)


def test_a_working_tree_deletion_does_not_change_what_is_built(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "internal" / "api" / "handler.go").unlink()
    proc, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode == 0
    assert parse_log(log)["handler"] == "package api"


def test_a_path_that_is_only_staged_fails_closed(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "internal" / "api" / "new.go").write_text("package api\n")
    git(repo, "add", "internal/api/new.go")
    (repo / "extra_root").mkdir()
    (repo / "extra_root" / "x.go").write_text("package x\n")
    git(repo, "add", "extra_root/x.go")
    proc, _, calls = run_build(tmp_path, repo, [*GO_ARGS, "extra_root"])
    assert_refused(proc, calls, "extra_root")


def test_missing_ignore_file_in_the_commit_fails_closed(tmp_path):
    repo = make_repo(tmp_path, skip=("infra/docker/Dockerfile.golang.dockerignore",))
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert_refused(proc, calls, "dockerignore")


def test_an_untracked_ignore_file_does_not_count(tmp_path):
    repo = make_repo(tmp_path, skip=("infra/docker/Dockerfile.golang.dockerignore",))
    (repo / "infra/docker/Dockerfile.golang.dockerignore").write_text("*\n")
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert_refused(proc, calls)


def test_an_empty_root_fails_closed(tmp_path):
    repo = make_repo(tmp_path)
    proc, _, calls = run_build(tmp_path, repo, [*GO_ARGS, "no_such_dir"])
    assert_refused(proc, calls, "no_such_dir")


def commit_special_entry(repo: Path, mode: str, oid: str, path: str) -> None:
    git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")
    git(repo, "commit", "-q", "-m", f"special {mode}")


def test_a_symlink_in_the_commit_is_refused(tmp_path):
    repo = make_repo(tmp_path)
    target = subprocess.run(
        [GIT, "hash-object", "-w", "--stdin"],
        cwd=repo,
        input="../../../etc",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    commit_special_entry(repo, "120000", target, "internal/api/link.go")
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert_refused(proc, calls, "internal/api/link.go")


def test_a_submodule_entry_in_the_commit_is_refused(tmp_path):
    repo = make_repo(tmp_path)
    commit_special_entry(repo, "160000", "1" * 40, "internal/vendor_mod")
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert_refused(proc, calls, "internal/vendor_mod")


@pytest.mark.parametrize(
    "dockerfile",
    ["../outside/Dockerfile.golang", "/etc/Dockerfile.golang", "infra/docker/other", "Dockerfile"],
)
def test_rejects_dockerfile_paths_outside_infra_docker(tmp_path, dockerfile):
    repo = make_repo(tmp_path)
    proc, _, calls = run_build(tmp_path, repo, [dockerfile, *GO_ARGS[1:]])
    assert proc.returncode != 0 and calls == []


@pytest.mark.parametrize("argv", [[], ["infra/docker/Dockerfile.golang"], GO_ARGS[:2]])
def test_rejects_missing_arguments(tmp_path, argv):
    repo = make_repo(tmp_path)
    proc, _, calls = run_build(tmp_path, repo, argv)
    assert proc.returncode != 0 and calls == []


def test_a_failing_build_propagates_and_still_removes_the_snapshot(tmp_path):
    repo = make_repo(tmp_path)
    proc, log, _ = run_build(tmp_path, repo, GO_ARGS, FAKE_BUILD_EXIT="7")
    assert proc.returncode == 7
    assert not Path(parse_log(log)["pwd"]).parent.exists()


def test_refuses_to_run_outside_a_git_checkout(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "scripts" / "image_build.sh")
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode != 0 and calls == []


def test_refuses_a_repository_without_a_commit(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "scripts" / "image_build.sh")
    git(repo, "init", "-q")
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode != 0 and calls == []


def archive_of(repo: Path) -> tarfile.TarFile:
    raw = subprocess.run(
        [
            GIT,
            "-c",
            "core.autocrlf=false",
            "archive",
            "--format=tar",
            "HEAD",
            "--",
            *GO_ARGS[3:],
            GO_ARGS[0],
            f"{GO_ARGS[0]}.dockerignore",
        ],
        cwd=repo,
        capture_output=True,
        check=True,
    ).stdout
    return tarfile.open(fileobj=io.BytesIO(raw))


def forged_archive(repo: Path, out: Path, mutate) -> None:
    src = archive_of(repo)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as dst:
        for member in src.getmembers():
            data = src.extractfile(member).read() if member.isfile() else None
            member, data = mutate(member, data)
            dst.addfile(member, io.BytesIO(data) if data is not None else None)
        extra = mutate(None, None)
        if extra:
            info, data = extra
            dst.addfile(info, io.BytesIO(data) if data is not None else None)
    out.write_bytes(buf.getvalue())


def member(name: str, data: bytes | None = b"x", kind: bytes = tarfile.REGTYPE, link: str = ""):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = len(data) if data is not None and kind == tarfile.REGTYPE else 0
    info.linkname = link
    info.mode = 0o644
    return info, data


def run_forged(tmp_path: Path, mutate):
    repo = make_repo(tmp_path)
    forged = tmp_path / "forged.tar"
    forged_archive(repo, forged, mutate)
    # The Dockerfile roots in the forged archive come from a git archive of the same commit.
    return run_build(tmp_path, repo, GO_ARGS, shim_git=True, FAKE_ARCHIVE=forged.as_posix())


def passthrough(extra=None):
    def mutate(m, d):
        return (extra() if extra else None) if m is None else (m, d)

    return mutate


def test_the_forgery_harness_itself_builds_when_nothing_is_forged(tmp_path):
    proc, log, calls = run_forged(tmp_path, passthrough())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert sorted(parse_log(log)["files"]) == sorted(GO_FILES)
    assert len(calls) == 1


def test_an_archive_member_that_is_not_in_the_commit_is_refused(tmp_path):
    proc, _, calls = run_forged(tmp_path, passthrough(lambda: member("cmd/smuggled.txt")))
    assert_refused(proc, calls)


def test_an_archive_symlink_member_is_refused(tmp_path):
    proc, _, calls = run_forged(
        tmp_path, passthrough(lambda: member("cmd/link", None, tarfile.SYMTYPE, "/etc/passwd"))
    )
    assert_refused(proc, calls)


def test_an_archive_hardlink_member_is_refused(tmp_path):
    proc, _, calls = run_forged(
        tmp_path, passthrough(lambda: member("cmd/hard", None, tarfile.LNKTYPE, "go.mod"))
    )
    assert_refused(proc, calls)


@pytest.mark.parametrize("name", ["../escape.txt", "/abs/escape.txt", "cmd/../../escape.txt"])
def test_an_archive_member_with_a_traversal_name_is_refused(tmp_path, name):
    proc, _, calls = run_forged(tmp_path, passthrough(lambda: member(name)))
    assert_refused(proc, calls)
    assert not (tmp_path / "escape.txt").exists()


def test_an_archive_whose_bytes_differ_from_the_commit_blob_is_refused(tmp_path):
    def mutate(m, d):
        if m is None:
            return None
        if m.name == "go.mod":
            return member("go.mod", b"module forged\n")
        return m, d

    proc, _, calls = run_forged(tmp_path, mutate)
    assert_refused(proc, calls, "commit")


def test_real_checkout_snapshot_is_exactly_the_head_tree_under_the_roots(tmp_path):
    """Runs the real script on this checkout with a fake docker, for both Dockerfiles."""
    head = git(ROOT, "rev-parse", "HEAD")
    cases = {
        "go": ("infra/docker/Dockerfile.golang", "orchestrator", GO_ROOTS),
        "web": ("infra/docker/Dockerfile.web", "web", ["web"]),
    }
    for name, (dockerfile, target, roots) in cases.items():
        work = tmp_path / name
        work.mkdir()
        proc, log, _ = run_build(work, ROOT, [dockerfile, target, f"helix-{name}:t", *roots])
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert f"commit {head}" in proc.stderr
        files = parse_log(log)["files"]
        tracked = subprocess.run(
            [
                GIT,
                "ls-tree",
                "-r",
                "-z",
                "--name-only",
                head,
                "--",
                dockerfile,
                *roots,
                f"{dockerfile}.dockerignore",
            ],
            cwd=ROOT,
            capture_output=True,
            check=True,
        ).stdout.decode()
        assert sorted(files) == sorted(p for p in tracked.split("\0") if p)
        rules = dockerignore.parse_rules((ROOT / f"{dockerfile}.dockerignore").read_text())
        assert any(dockerignore.included(f, rules) for f in files)
        assert not [f for f in files if f.startswith(("evals/", "data/", "worker/", ".git/"))]


@pytest.mark.parametrize("name", ["stray_dir", "cmd/extra_empty_dir", "infra/docker/nested/empty"])
def test_an_archive_directory_the_commit_does_not_imply_is_refused(tmp_path, name):
    proc, _, calls = run_forged(
        tmp_path, passthrough(lambda: member(name + "/", None, tarfile.DIRTYPE))
    )
    assert_refused(proc, calls, "director")
