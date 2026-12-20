"""Offline regression tests: the image build contexts are tracked-only and credential-free."""

import shutil
import subprocess
from pathlib import Path

import dockerignore
import pytest

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
GO_IGNORE = HERE / "Dockerfile.go.dockerignore"
WEB_IGNORE = HERE / "Dockerfile.web.dockerignore"
GO_RULES = dockerignore.parse_rules(GO_IGNORE.read_text())
WEB_RULES = dockerignore.parse_rules(WEB_IGNORE.read_text())
HAS_GIT = shutil.which("git") is not None

# Never allowed into any image context, whichever directory they sit in.
NEVER = [
    ".env",
    ".git/HEAD",
    "data/corpus.jsonl",
    "data/spans.jsonl",
    "evals/datasets/hotpotqa_dev_holdout_500.jsonl",
    "evals/baselines/hotpotqa_dev_100_baseline.json",
    "worker/helix/worker/__main__.py",
    "docs/PROJECT.md",
    "HANDOFF.md",
    ".github/workflows/ci.yml",
    "infra/helm/helix/templates/secrets.yaml",
    "scripts/image_smoke.sh",
    "cmd/orchestrator/.env",
    "cmd/orchestrator/.env.local",
    "internal/store/.git/config",
    "internal/config/prod.env",
    "internal/config/credentials.json",
    "internal/config/aws-credentials",
    "internal/api/client_secret.json",
    "internal/tls/server.key",
    "internal/tls/server.pem",
    "internal/tls/ca.crt",
    "migrations/.env",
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
    "web/tsconfig.tsbuildinfo",
    "web/next-env.d.ts",
]

GO_INCLUDED = [
    "go.mod",
    "go.sum",
    "cmd/orchestrator/main.go",
    "cmd/collector/main.go",
    "internal/api/handler.go",
    "internal/clickhouse/schema.go",
    "gen/go/helix/v1/types.pb.go",
    "migrations/202606150001_initial_schema.up.sql",
    "migrations/clickhouse/202606150001_initial_schema.sql",
]

WEB_INCLUDED = [
    "web/package.json",
    "web/package-lock.json",
    "web/next.config.mjs",
    "web/tsconfig.json",
    "web/tailwind.config.ts",
    "web/postcss.config.mjs",
    "web/.eslintrc.json",
    "web/.gitignore",
    "web/app/layout.tsx",
    "web/middleware.ts",
    "web/lib/api-types.ts",
]


@pytest.mark.parametrize("path", NEVER)
def test_credential_like_and_unrelated_paths_are_excluded_from_both_contexts(path):
    assert not dockerignore.included(path, GO_RULES), f"go context: {path}"
    assert not dockerignore.included(path, WEB_RULES), f"web context: {path}"


@pytest.mark.parametrize("path", GO_INCLUDED)
def test_go_context_has_what_the_go_images_need(path):
    assert dockerignore.included(path, GO_RULES), path


@pytest.mark.parametrize("path", WEB_INCLUDED)
def test_web_context_has_what_the_web_image_needs(path):
    assert dockerignore.included(path, WEB_RULES), path


@pytest.mark.parametrize(
    "path", ["web/package.json", "web/app/layout.tsx", "worker/helix/cli.py", "evals/datasets/x"]
)
def test_go_context_has_no_web_worker_or_eval_files(path):
    assert not dockerignore.included(path, GO_RULES), path


@pytest.mark.parametrize(
    "path", ["go.mod", "cmd/orchestrator/main.go", "migrations/202606150001_initial_schema.up.sql"]
)
def test_web_context_has_no_go_files(path):
    assert not dockerignore.included(path, WEB_RULES), path


def test_go_test_sources_stay_out_of_the_go_context():
    assert not dockerignore.included("internal/api/handler_test.go", GO_RULES)
    assert not dockerignore.included("cmd/orchestrator/main_test.go", GO_RULES)


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
def test_every_tracked_file_the_dockerfiles_copy_is_still_included():
    go = subprocess.run(
        ["git", "ls-files", "go.mod", "go.sum", "cmd", "internal", "gen", "migrations"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    web = subprocess.run(
        ["git", "ls-files", "web"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    assert go and web
    # Tests and generated-on-build files are intentionally dropped; nothing else may be.
    dropped_go = [
        p for p in go if not dockerignore.included(p, GO_RULES) and not p.endswith("_test.go")
    ]
    dropped_web = [p for p in web if not dockerignore.included(p, WEB_RULES)]
    assert dropped_go == []
    assert dropped_web == []


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
@pytest.mark.parametrize("ignore_file", [GO_IGNORE, WEB_IGNORE], ids=["go", "web"])
def test_tracked_context_files_hold_no_credential_shaped_names(ignore_file):
    suspicious = ("secret", "credential", ".env", ".pem", ".key", ".p12", ".pfx", ".npmrc")
    carried = dockerignore.context_files(ROOT, ignore_file)
    assert carried
    assert [p for p in carried if any(s in p.lower() for s in suspicious)] == []


def init_repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text("{}")
    (tmp_path / "web" / ".gitignore").write_text(".env*\nnode_modules\nstray-ignored/\n")
    (tmp_path / "go.mod").write_text("module x\n")
    (tmp_path / "cmd").mkdir()
    (tmp_path / "cmd" / "main.go").write_text("package main\n")
    git("add", ".")
    return tmp_path


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
@pytest.mark.parametrize("ignore_file", [GO_IGNORE, WEB_IGNORE], ids=["go", "web"])
def test_untracked_credentials_are_excluded_but_stray_untracked_files_are_flagged(
    tmp_path, ignore_file
):
    repo = init_repo(tmp_path)
    for rel in ("web/.env.local", "web/.npmrc", "web/credentials.json", "web/node_modules/x/y.js"):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("TOKEN=abc")
    (repo / "data").mkdir()
    (repo / "data" / "corpus.jsonl").write_text("{}")
    assert dockerignore.context_leaks(repo, ignore_file) == []

    stray = "web" if ignore_file is WEB_IGNORE else "cmd"
    (repo / stray).mkdir(exist_ok=True)
    (repo / stray / "notes.txt").write_text("scratch")
    leaks = dockerignore.context_leaks(repo, ignore_file)
    assert any(f"{stray}/notes.txt" in leak for leak in leaks)


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
def test_gitignored_but_present_files_are_not_safe_either(tmp_path):
    repo = init_repo(tmp_path)
    (repo / "web" / "stray-ignored").mkdir()
    (repo / "web" / "stray-ignored" / "a.txt").write_text("x")
    leaks = dockerignore.context_leaks(repo, WEB_IGNORE)
    assert any("web/stray-ignored/" in leak for leak in leaks)


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
def test_context_check_reports_git_failure(tmp_path):
    assert dockerignore.context_leaks(tmp_path, WEB_IGNORE)


@pytest.mark.skipif(not HAS_GIT, reason="git not installed")
@pytest.mark.parametrize("ignore_file", [GO_IGNORE, WEB_IGNORE], ids=["go", "web"])
def test_this_checkout_has_no_untracked_file_in_either_context(ignore_file):
    leaks = dockerignore.context_leaks(ROOT, ignore_file)
    assert leaks == [], "remove or git-add these before building images:\n" + "\n".join(leaks)
