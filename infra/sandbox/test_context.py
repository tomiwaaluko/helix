"""Offline regression tests: the image build context must not carry untracked credentials."""

import shutil
import subprocess
from pathlib import Path

import ignore
import pytest

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
IGNORE = HERE / "Dockerfile.dockerignore"
RULES = ignore.parse_rules(IGNORE.read_text())
HAS_GIT = shutil.which("git") is not None


@pytest.mark.parametrize(
    "path",
    [
        "web/.env",
        "web/.env.local",
        "web/.env.production.local",
        "web/app/.env.local",
        "web/config.env",
        "web/.envrc",
        "web/.npmrc",
        "web/.netrc",
        "web/.vercel/project.json",
        "web/credentials.json",
        "web/aws-credentials",
        "web/app/client_secret.json",
        "web/tls/server.key",
        "web/tls/server.pem",
        "web/tls/ca.crt",
        "web/node_modules/next/package.json",
        "web/.next/BUILD_ID",
        "cmd/orchestrator/.env",
        "internal/store/.git/config",
        "web/tsconfig.tsbuildinfo",
        ".env",
        "worker/helix/anything.py",
        "data/corpus.jsonl",
        "evals/datasets/hotpotqa_dev_holdout_500.jsonl",
        ".git/HEAD",
    ],
)
def test_credential_like_and_unrelated_paths_are_excluded(path):
    assert not ignore.included(path, RULES), path


@pytest.mark.parametrize(
    "path",
    [
        "go.mod",
        "go.sum",
        "cmd/orchestrator/main.go",
        "internal/api/handler.go",
        "gen/go/helix/v1/types.pb.go",
        "migrations/202606150001_initial_schema.up.sql",
        "web/package.json",
        "web/package-lock.json",
        "web/next.config.mjs",
        "web/app/layout.tsx",
        "web/middleware.ts",
        "web/.gitignore",
    ],
)
def test_files_the_images_need_are_included(path):
    assert ignore.included(path, RULES), path


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
def test_every_tracked_file_the_dockerfile_copies_is_still_included():
    out = subprocess.run(
        ["git", "ls-files", "go.mod", "go.sum", "cmd", "internal", "gen", "migrations", "web"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    dropped = [p for p in out if not ignore.included(p, RULES)]
    assert dropped == []


def init_repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text("{}")
    (tmp_path / "web" / ".gitignore").write_text(".env*\nnode_modules\nstray-ignored/\n")
    git("add", ".")
    return tmp_path


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
def test_untracked_credentials_are_excluded_but_stray_untracked_files_are_flagged(tmp_path):
    repo = init_repo(tmp_path)
    for rel in ("web/.env.local", "web/.npmrc", "web/credentials.json", "web/node_modules/x/y.js"):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("TOKEN=abc")
    assert ignore.context_leaks(repo, IGNORE) == []
    (repo / "web" / "notes.txt").write_text("scratch")
    (repo / "web" / "stray-ignored").mkdir()
    (repo / "web" / "stray-ignored" / "a.txt").write_text("x")
    leaks = ignore.context_leaks(repo, IGNORE)
    assert any("web/notes.txt" in leak for leak in leaks)
    assert any("web/stray-ignored/" in leak for leak in leaks), (
        "gitignored files are not safe either"
    )


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
def test_context_check_reports_git_failure(tmp_path):
    assert ignore.context_leaks(tmp_path, IGNORE)
