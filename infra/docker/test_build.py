"""Offline regressions for scripts/image_build.sh: builds start from a tracked-only snapshot."""

import os
import shutil
import subprocess
from pathlib import Path

import dockerignore
import pytest

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
SCRIPT = ROOT / "scripts" / "image_build.sh"
BASH = shutil.which("bash")
GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(BASH is None or GIT is None, reason="bash and git required")

FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_CALLS"
if [ "$1" = build ]; then
  here=$(cygpath -w "$(pwd)" 2>/dev/null || pwd)
  {
    echo "args: $*"
    echo "pwd: $here"
    echo "buildkit: ${DOCKER_BUILDKIT-}"
    echo "gomod: $(cat go.mod 2>/dev/null)"
    echo "files:"
    find . -type f | sort | sed 's|^\./||'
  } > "$FAKE_BUILD_LOG"
fi
exit "${FAKE_BUILD_EXIT:-0}"
"""

GO_ROOTS = ["go.mod", "go.sum", "cmd", "internal", "gen", "migrations"]


def sh(cwd: Path, *argv: str) -> None:
    subprocess.run(argv, cwd=cwd, check=True, capture_output=True)


def make_repo(tmp_path: Path) -> Path:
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
        "infra/docker/Dockerfile.go": "FROM scratch\n",
        "infra/docker/Dockerfile.go.dockerignore": "*\n",
        "infra/docker/Dockerfile.web": "FROM scratch\n",
        ".gitignore": "local.cfg\n",
    }
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, newline="\n")
    sh(repo, "git", "init", "-q")
    sh(repo, "git", "add", ".")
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
    tmp_path: Path, repo: Path, argv: list[str], **extra: str
) -> tuple[subprocess.CompletedProcess, Path, list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "docker").write_text(FAKE_DOCKER, newline="\n")
    (bindir / "docker").chmod(0o755)
    calls = tmp_path / "calls.log"
    build_log = tmp_path / "build.log"
    calls.write_text("")
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "DOCKER": (bindir / "docker").as_posix(),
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


GO_ARGS = ["infra/docker/Dockerfile.go", "orchestrator", "helix-orchestrator:test", *GO_ROOTS]


def parse_log(path: Path) -> dict:
    text = path.read_text()
    head, _, files = text.partition("files:\n")
    fields = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
    fields["files"] = [f for f in files.splitlines() if f]
    return fields


def test_untracked_and_ignored_files_never_reach_the_build(tmp_path):
    repo = make_repo(tmp_path)
    add_strays(repo)
    proc, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    files = parse_log(log)["files"]
    assert sorted(files) == sorted(
        [
            "go.mod",
            "go.sum",
            "cmd/orchestrator/main.go",
            "internal/api/handler.go",
            "gen/go/types.pb.go",
            "migrations/001_init.up.sql",
            "infra/docker/Dockerfile.go",
            "infra/docker/Dockerfile.go.dockerignore",
        ]
    )


def test_tracked_files_outside_the_requested_roots_are_not_copied(tmp_path):
    repo = make_repo(tmp_path)
    _, log, _ = run_build(tmp_path, repo, GO_ARGS)
    files = parse_log(log)["files"]
    assert not [f for f in files if f.startswith(("evals/", "data/", "web/", "scripts/"))]
    assert "infra/docker/Dockerfile.web" not in files


def test_builds_inside_a_temporary_snapshot_that_is_removed_afterwards(tmp_path):
    repo = make_repo(tmp_path)
    _, log, _ = run_build(tmp_path, repo, GO_ARGS)
    fields = parse_log(log)
    snap = Path(fields["pwd"])
    assert snap.resolve() != repo.resolve()
    assert repo.resolve() not in snap.resolve().parents
    assert not snap.exists(), "snapshot must be cleaned up"


def test_build_command_uses_buildkit_relative_paths_and_the_snapshot_as_context(tmp_path):
    repo = make_repo(tmp_path)
    _, log, calls = run_build(tmp_path, repo, GO_ARGS)
    fields = parse_log(log)
    assert fields["buildkit"] == "1"
    assert fields["args"] == (
        "build -f infra/docker/Dockerfile.go --target orchestrator -t helix-orchestrator:test ."
    )
    assert len([c for c in calls if c.startswith("docker")]) == 1


def test_snapshot_carries_working_tree_edits_of_tracked_files(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "go.mod").write_text("module edited\n", newline="\n")
    _, log, _ = run_build(tmp_path, repo, GO_ARGS)
    assert parse_log(log)["gomod"] == "module edited"


def test_a_deleted_tracked_file_fails_closed_without_building(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "internal" / "api" / "handler.go").unlink()
    proc, log, calls = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode != 0
    assert not log.exists() and calls == []


def test_missing_ignore_file_fails_closed_without_building(tmp_path):
    repo = make_repo(tmp_path)
    sh(repo, "git", "rm", "-q", "--cached", "infra/docker/Dockerfile.go.dockerignore")
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode != 0
    assert "dockerignore" in proc.stderr
    assert calls == []


def test_an_untracked_ignore_file_does_not_count(tmp_path):
    repo = make_repo(tmp_path)
    sh(repo, "git", "rm", "-q", "--cached", "infra/docker/Dockerfile.go.dockerignore")
    assert (repo / "infra/docker/Dockerfile.go.dockerignore").exists()
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode != 0 and calls == []


def test_an_empty_root_fails_closed(tmp_path):
    repo = make_repo(tmp_path)
    proc, _, calls = run_build(tmp_path, repo, [*GO_ARGS, "no_such_dir"])
    assert proc.returncode != 0
    assert "no_such_dir" in proc.stderr
    assert calls == []


@pytest.mark.parametrize(
    "dockerfile",
    ["../outside/Dockerfile.go", "/etc/Dockerfile.go", "infra/docker/other", "Dockerfile"],
)
def test_rejects_dockerfile_paths_outside_infra_docker(tmp_path, dockerfile):
    repo = make_repo(tmp_path)
    proc, _, calls = run_build(tmp_path, repo, [dockerfile, *GO_ARGS[1:]])
    assert proc.returncode != 0 and calls == []


@pytest.mark.parametrize("argv", [[], ["infra/docker/Dockerfile.go"], GO_ARGS[:2]])
def test_rejects_missing_arguments(tmp_path, argv):
    repo = make_repo(tmp_path)
    proc, _, calls = run_build(tmp_path, repo, argv)
    assert proc.returncode != 0 and calls == []


def test_a_failing_build_propagates_and_still_removes_the_snapshot(tmp_path):
    repo = make_repo(tmp_path)
    proc, log, _ = run_build(tmp_path, repo, GO_ARGS, FAKE_BUILD_EXIT="7")
    assert proc.returncode == 7
    assert not Path(parse_log(log)["pwd"]).exists()


def test_refuses_to_run_outside_a_git_checkout(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, repo / "scripts" / "image_build.sh")
    proc, _, calls = run_build(tmp_path, repo, GO_ARGS)
    assert proc.returncode != 0 and calls == []


def test_real_checkout_snapshot_is_exactly_the_tracked_files_the_contexts_allow(tmp_path):
    """Runs the real script on this checkout with a fake docker, for both Dockerfiles."""
    cases = {
        "go": ("infra/docker/Dockerfile.go", "orchestrator", GO_ROOTS),
        "web": ("infra/docker/Dockerfile.web", "web", ["web"]),
    }
    for name, (dockerfile, target, roots) in cases.items():
        work = tmp_path / name
        work.mkdir()
        proc, log, _ = run_build(work, ROOT, [dockerfile, target, f"helix-{name}:t", *roots])
        assert proc.returncode == 0, proc.stdout + proc.stderr
        files = parse_log(log)["files"]
        tracked = subprocess.run(
            [GIT, "ls-files", "-z", "--", dockerfile, f"{dockerfile}.dockerignore", *roots],
            cwd=ROOT,
            capture_output=True,
            check=True,
        ).stdout.decode()
        assert sorted(files) == sorted(p for p in tracked.split("\0") if p)
        rules = dockerignore.parse_rules((ROOT / f"{dockerfile}.dockerignore").read_text())
        assert any(dockerignore.included(f, rules) for f in files)
        assert not [f for f in files if f.startswith(("evals/", "data/", "worker/", ".git/"))]
