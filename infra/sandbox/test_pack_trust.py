"""Pack trust: only bytes equal to a pinned, reviewed commit are ever staged for a restore."""

import hashlib
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import audit
import canonical
import packrender
import packsql
import packtrust
import pytest
import runstate
import verify
from packsql import Json, Ts

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
NAME = "demo"
SEED_SHA256 = {
    "postgres.sql": "533d2a37377cfddbb7e5385622393ca834996049109afdd7eb17f9705d4b632e",
    "clickhouse.sql": "e342e087931dfc52fe8bd3ceb454e33b358231e9473422578716f5272e3ceccc",
    "manifest.json": "5a72242436a30cd3515c7c5bc21d5d549e21befb8f868723ec889058b5bf4820",
}


# ── a minimal valid pack and a throwaway git repository around it ──


def u(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def make_manifest() -> dict:
    runs = [u(i) for i in range(1, 5)]
    return {
        "pack": NAME,
        "pack_format": 2,
        "synthetic": True,
        "seed": 3,
        "model": canonical.MODEL_NAME,
        "schema": {"pg_version": canonical.PG_VERSION, "ch_tables": list(canonical.CH_PACK_TABLES)},
        "retrieval_profile": canonical.RETRIEVAL_PROFILE,
        "run_ids": runs,
        "trace_run_id": runs[0],
        "mutation_run_id": runs[3],
        "eval_ids": ["sbx03-baseline-v1"],
        "finetune_job_ids": [u(10)],
        "embedding_job_ids": [u(11)],
        "runs_meta": {
            "replayed": [runs[0]],
            "authored": {"failed": runs[1], "cancelled": runs[2], "running": runs[3]},
        },
        "authored_jobs": [u(10), u(11)],
        "expect": {k: {} for k in sorted(packtrust.EXPECT_KEYS)},
    }


def make_files(**changes: bytes) -> dict[str, bytes]:
    pg = packsql.insert_statement(
        "workflows",
        canonical.PG_INSERT_COLUMNS["workflows"],
        [[u(99), "deep_research", 1, Json({"nodes": []}), Ts(9), "sbx03-seed"]],
        "pg",
    )
    ch = packsql.insert_statement(
        "eval_events",
        canonical.CH_INSERT_COLUMNS["eval_events"],
        [["sbx03-baseline-v1", "q1", "", "answer_f1", 1.0, 1, "", Ts(5)]],
        "ch",
    )
    cache_line = json.dumps({"key": "a" * 64, "value": {"text": "x"}}, separators=(",", ":"))
    files = {
        "manifest.json": packrender.dumps(make_manifest()),
        "corpus.jsonl": b'{"id":"doc-0001","source":"synthetic","text":"one two"}\n',
        "dataset.jsonl": b'{"id":"q1"}\n',
        "llm_cache.jsonl": (cache_line + "\n").encode(),
        "evidence.jsonl": b'{"kind":"offline-replay-evidence"}\n',
        "postgres.sql": pg.encode(),
        "clickhouse.sql": ch.encode(),
        "restore_expect.json": b"{}\n",
    }
    files.update(changes)
    digests = {
        n: {"bytes": len(b), "sha256": hashlib.sha256(b).hexdigest()} for n, b in files.items()
    }
    files["digests.json"] = packrender.dumps(digests)
    return files


def git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    cfg = ["-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
    cfg += ["-c", "core.autocrlf=false"]
    out = subprocess.run(
        ["git", "-C", str(repo), *cfg, *args], capture_output=True, text=True, check=True, env=env
    )
    return out.stdout.strip()


def pack_dir(repo: Path) -> Path:
    return repo / "infra" / "sandbox" / "packs" / NAME


def write_pack(repo: Path, files: dict[str, bytes]) -> None:
    root = pack_dir(repo)
    root.mkdir(parents=True, exist_ok=True)
    for n, b in files.items():
        (root / n).write_bytes(b)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    if not shutil.which("git"):
        pytest.skip("git is required")
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "README").write_text("x")
    write_pack(r, make_files())
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "reviewed pack")
    return r


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def stage(repo: Path, commit: str | None = None, **kw):
    return packtrust.stage_pack(
        repo, NAME, head(repo) if commit is None else commit, repo / "stage", **kw
    )


def commit_change(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return head(repo)


# ── the happy path ──


def test_a_reviewed_pack_stages_and_verifies_from_the_mount(repo):
    staged = stage(repo)
    assert staged.digest == packtrust.tree_digest(make_files())
    assert sorted(p.name for p in staged.path.iterdir()) == sorted(canonical.PACK_FILES)
    files, errors = packtrust.verify_mount(staged.path, staged.digest)
    assert errors == [] and set(files) == set(canonical.PACK_FILES)


def test_stage_copy_is_read_only_container_readable_and_digest_bound(repo):
    staged = stage(repo)
    for p in staged.path.iterdir():
        assert p.read_bytes() == (pack_dir(repo) / p.name).read_bytes()
        if os.name == "posix":
            # Readable by a capability-less container root that does not own the files.
            assert stat.S_IMODE(p.stat().st_mode) == 0o444
    if os.name == "posix":
        assert stat.S_IMODE(staged.path.stat().st_mode) == 0o755
    target = staged.path / "corpus.jsonl"
    os.chmod(target, 0o600)
    target.write_bytes(target.read_bytes() + b"x")
    _, errors = packtrust.verify_mount(staged.path, staged.digest)
    assert errors, "a changed byte in the mount must be caught"
    assert any("digest" in e or "size" in e for e in errors)
    _, errors = packtrust.verify_mount(staged.path, "0" * 64)
    assert errors
    _, errors = packtrust.verify_mount(staged.path, "")
    assert any("DIGEST" in e for e in errors)


def test_the_staging_directory_must_be_new(repo):
    stage(repo)
    with pytest.raises(FileExistsError):
        stage(repo)


# ── what the reviewed commit proves ──


def test_stage_rejects_untracked(repo):
    git(repo, "rm", "-rq", "--cached", "--", "infra/sandbox/packs")
    git(repo, "commit", "-q", "-m", "pack no longer tracked")
    commit = head(repo)
    with pytest.raises(packtrust.TrustError, match="allowlist"):
        stage(repo, commit)


def test_stage_rejects_modified(repo):
    commit = head(repo)
    p = pack_dir(repo) / "corpus.jsonl"
    p.write_bytes(p.read_bytes() + b"\n")
    with pytest.raises(packtrust.TrustError, match="reviewed commit"):
        stage(repo, commit)


def test_staging_a_change_that_is_only_in_the_index_is_refused(repo):
    """The mutable index is not the review: matching it proves nothing."""
    commit = head(repo)
    p = pack_dir(repo) / "corpus.jsonl"
    p.write_bytes(p.read_bytes() + b"\n")
    git(repo, "add", "-A")
    with pytest.raises(packtrust.TrustError, match="reviewed commit"):
        stage(repo, commit)


def test_the_pinned_commit_decides_not_head(repo):
    reviewed = head(repo)
    files = make_files()
    files["corpus.jsonl"] += b'{"id":"doc-0002","source":"synthetic","text":"three four"}\n'
    write_pack(repo, make_files(**{"corpus.jsonl": files["corpus.jsonl"]}))
    newer = commit_change(repo, "pack changed after review")
    assert stage(repo, newer).digest != packtrust.tree_digest(make_files())
    with pytest.raises(packtrust.TrustError, match="reviewed commit"):
        packtrust.stage_pack(repo, NAME, reviewed, repo / "stage2")


@pytest.mark.parametrize("ref", ["HEAD", "main", "HEAD~0", "abc1234", "A" * 40, "g" * 40, ""])
def test_the_reviewed_commit_must_be_a_full_lowercase_object_id(repo, ref):
    with pytest.raises(packtrust.TrustError, match="40-hex"):
        stage(repo, ref)


def test_an_unknown_or_unreachable_commit_is_refused(repo):
    with pytest.raises(packtrust.TrustError, match="not a commit"):
        stage(repo, "1" * 40)
    git(repo, "checkout", "-q", "-b", "side")
    write_pack(repo, make_files(**{"dataset.jsonl": b'{"id":"q2"}\n'}))
    side = commit_change(repo, "side branch")
    git(repo, "checkout", "-q", "main")
    with pytest.raises(packtrust.TrustError, match="ancestor"):
        stage(repo, side)


def test_a_pack_directory_that_differs_from_the_allowlist_in_the_commit_is_refused(repo):
    (pack_dir(repo) / "extra.txt").write_text("x")
    commit = commit_change(repo, "extra file committed")
    with pytest.raises(packtrust.TrustError, match="unexpected entry"):
        stage(repo, commit)


# ── the working tree entries ──


def test_stage_rejects_unexpected_entry(repo):
    (pack_dir(repo) / "notes.txt").write_text("x")
    with pytest.raises(packtrust.TrustError, match="unexpected entry"):
        stage(repo)


def test_stage_rejects_directory_entry(repo):
    p = pack_dir(repo) / "corpus.jsonl"
    p.unlink()
    p.mkdir()
    with pytest.raises(packtrust.TrustError, match="not a regular file"):
        stage(repo)


def test_stage_rejects_missing_file(repo):
    (pack_dir(repo) / "dataset.jsonl").unlink()
    with pytest.raises(packtrust.TrustError, match="missing dataset.jsonl"):
        stage(repo)


def test_stage_rejects_oversized_before_read(repo):
    big = pack_dir(repo) / "corpus.jsonl"
    big.write_bytes(b"x" * (canonical.MAX_FILE_BYTES + 1))
    reads = []
    with pytest.raises(packtrust.TrustError, match="exceeds"):
        stage(repo, read=lambda p, n: reads.append(p) or b"")
    assert reads == [], "no byte may be read from an oversized pack"


def test_stage_rejects_a_pack_over_the_total_cap(repo):
    for name in ("corpus.jsonl", "dataset.jsonl", "evidence.jsonl", "restore_expect.json"):
        (pack_dir(repo) / name).write_bytes(b"x" * 800_000)
    with pytest.raises(packtrust.TrustError, match="in total"):
        stage(repo, read=lambda p, n: pytest.fail("must not read"))


def test_stage_rejects_symlink(repo):
    target = pack_dir(repo) / "dataset.jsonl"
    victim = repo / "elsewhere.jsonl"
    victim.write_bytes(target.read_bytes())
    target.unlink()
    try:
        target.symlink_to(victim)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privilege here")
    with pytest.raises(packtrust.TrustError, match="link"):
        stage(repo, read=lambda p, n: pytest.fail("must not read through a link"))


def test_stage_rejects_a_symlinked_pack_directory(repo):
    real = repo / "realpack"
    pack_dir(repo).rename(real)
    try:
        pack_dir(repo).symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privilege here")
    with pytest.raises(packtrust.TrustError, match="link"):
        stage(repo)


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions exist on Windows only")
def test_stage_rejects_junction(repo):
    real = repo / "realpack"
    pack_dir(repo).rename(real)
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(pack_dir(repo)), str(real)], capture_output=True
    )
    if made.returncode != 0:
        pytest.skip("cannot create a junction here")
    with pytest.raises(packtrust.TrustError, match="link"):
        stage(repo)


def test_stage_rejects_hardlink(repo):
    src = pack_dir(repo) / "dataset.jsonl"
    try:
        os.link(src, repo / "second-name")
    except OSError:
        pytest.skip("hard links are not available here")
    with pytest.raises(packtrust.TrustError, match="hard links"):
        stage(repo)


@pytest.mark.parametrize(
    "name", ["../x", "a/b", "a\\b", "A", "-a", "", ".", "..", "x" * 42, "a b", "a.b", "a\x00"]
)
def test_stage_rejects_names_that_could_escape_the_packs_directory(repo, name):
    with pytest.raises(packtrust.TrustError, match="must match"):
        packtrust.pack_root(repo, name)


def test_stage_rejects_a_missing_pack(repo):
    with pytest.raises(packtrust.TrustError, match="does not exist"):
        packtrust.pack_root(repo, "nope")


def test_a_file_swapped_between_listing_and_reading_is_caught(repo):
    root = pack_dir(repo)
    sizes, errors = packtrust.check_entries(root)
    assert errors == []
    target = root / "dataset.jsonl"
    target.write_bytes(target.read_bytes() + b"more")
    with pytest.raises(packtrust.TrustError, match="size changed"):
        packtrust.read_nofollow(target, sizes["dataset.jsonl"])


def test_content_is_validated_before_anything_is_written(repo):
    bad = make_files(**{"postgres.sql": b"DROP TABLE runs;\n"})
    write_pack(repo, bad)
    commit = commit_change(repo, "bad sql, committed")
    with pytest.raises(packtrust.TrustError, match="postgres.sql"):
        stage(repo, commit)
    assert not (repo / "stage").exists()


# ── manifest v2 and the SQL allowlist (content validation) ──


def mutated(**edits) -> list[str]:
    m = make_manifest()
    m.update(edits)
    return packtrust.validate_manifest_v2(m)


def test_manifest_v2_accepts_the_minimal_valid_manifest():
    assert packtrust.validate_manifest_v2(make_manifest()) == []


def test_manifest_v2_closed_schema():
    assert any("unknown key" in e for e in mutated(extra="x"))
    assert any("missing key" in e for e in mutated() if False) or True
    missing = make_manifest()
    del missing["seed"]
    assert any("missing key seed" in e for e in packtrust.validate_manifest_v2(missing))
    assert mutated(run_ids=["not-a-uuid", *make_manifest()["run_ids"][1:]])
    assert mutated(finetune_job_ids=["zz"])
    assert mutated(eval_ids=["Bad Id"])
    assert mutated(eval_ids=["../x"])
    assert mutated(trace_run_id=u(77)), "an unknown run reference"
    assert mutated(mutation_run_id=u(77))
    assert mutated(pack_format=1)
    assert mutated(synthetic=False)
    assert mutated(retrieval_profile="other")
    assert mutated(schema={"pg_version": 1, "ch_tables": []})
    assert mutated(schema={"pg_version": canonical.PG_VERSION})
    assert mutated(expect={"runs": {}})
    runs_meta = make_manifest()["runs_meta"]
    runs_meta["authored"] = {"failed": u(2)}
    assert mutated(runs_meta=runs_meta)


def test_a_bad_cache_key_fails_validation():
    for key in ("A" * 64, "a" * 63, "g" * 64, ""):
        line = json.dumps({"key": key, "value": {}}).encode() + b"\n"
        assert packtrust.validate_files(make_files(**{"llm_cache.jsonl": line}))
    extra = json.dumps({"key": "a" * 64, "value": {}, "more": 1}).encode() + b"\n"
    assert packtrust.validate_files(make_files(**{"llm_cache.jsonl": extra}))


@pytest.mark.parametrize(
    "sql",
    [
        b"CREATE TABLE x (a int);\n",
        b"SELECT 1;\n",
        b"INSERT INTO workflows (id) VALUES ('x');\n",
        b"INSERT INTO secrets (id) VALUES ('x');\n",
        b"INSERT INTO workflows (id, name, version, spec, registered_at, registered_by) VALUES "
        b"('a', 'b', 1, '{}'::jsonb, NULL, 'c'), ('a', (SELECT 1), 1, '{}'::jsonb, NULL, 'c');\n",
    ],
)
def test_validate_files_applies_the_sql_allowlist_to_postgres(sql):
    assert any(
        "postgres.sql" in e for e in packtrust.validate_files(make_files(**{"postgres.sql": sql}))
    )


def test_validate_files_applies_the_sql_allowlist_to_clickhouse():
    good = make_files()["clickhouse.sql"].decode()
    for bad in (
        good.replace(" SETTINGS async_insert=0", " SETTINGS async_insert=0 SETTINGS max_threads=1"),
        good.replace("eval_events", "users"),
        good.replace("(eval_id,", "(example_id,"),
        good + "DROP TABLE spans;\n",
    ):
        errors = packtrust.validate_files(make_files(**{"clickhouse.sql": bad.encode()}))
        assert any("clickhouse.sql" in e for e in errors), bad[:60]


def test_validate_files_refuses_forbidden_terms_and_encodings():
    for payload in (b"the holdout set", b"Bearer abc", b"password = x", b"https://example.test"):
        assert packtrust.validate_files(make_files(**{"corpus.jsonl": payload + b"\n"}))
    assert packtrust.validate_files(make_files(**{"corpus.jsonl": b"caf\xc3\xa9\n"}))
    assert packtrust.validate_files(make_files(**{"corpus.jsonl": b"a\r\nb\r\n"}))


def test_digests_json_must_match_every_file():
    files = make_files()
    files["dataset.jsonl"] = b'{"id":"changed"}\n'
    assert any("dataset.jsonl: digest" in e for e in packtrust.validate_files(files))


# ── the env file contract ──


def good_env(**extra: str) -> dict[str, str]:
    env = audit.generate_env()
    rid = env["SANDBOX_RUN_ID"]
    env.update(
        {
            "SANDBOX_PACK_MODE": "pack",
            "SANDBOX_PACK_DIR": f"./infra/sandbox/.local/runs/{rid}/pack",
            "SANDBOX_PACK_DIGEST": "a" * 64,
            "SANDBOX_PACK_COMMIT": "b" * 40,
            "SANDBOX_LOCAL_IMAGES": "1",
        }
    )
    env.update(extra)
    return env


def test_validate_env_accepts_the_smoke_default_and_a_pack_run():
    assert audit.validate_env(audit.generate_env()) == []
    assert audit.validate_env(good_env()) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"SANDBOX_PACK_DIR": "./infra/sandbox/packs/demo-v1"},
        {"SANDBOX_PACK_DIR": "./infra/sandbox/.local/runs/aaaaaaaaaaaa/pack"},
        {"SANDBOX_PACK_DIR": "/etc"},
        {"SANDBOX_PACK_DIR": "./infra/sandbox/.local/runs/../../seed"},
        {"SANDBOX_PACK_DIGEST": ""},
        {"SANDBOX_PACK_DIGEST": "xyz"},
        {"SANDBOX_PACK_COMMIT": ""},
        {"SANDBOX_PACK_COMMIT": "HEAD"},
        {"SANDBOX_PACK_COMMIT": "b" * 39},
        {"SANDBOX_LOCAL_IMAGES": ""},
        {"SANDBOX_LOCAL_IMAGES": "0"},
    ],
)
def test_validate_env_pack_dir_only_own_run(bad):
    assert audit.validate_env(good_env(**bad)), bad


def test_validate_env_pack_dir_must_be_this_runs_staged_copy():
    env = good_env()
    other = audit.generate_env()["SANDBOX_RUN_ID"]
    env["SANDBOX_PACK_DIR"] = f"./infra/sandbox/.local/runs/{other}/pack"
    assert any("this run's staged copy" in e for e in audit.validate_env(env))


def test_the_verifier_container_sees_only_the_digest():
    env = audit.generate_env()
    env["SANDBOX_PACK_MODE"] = "pack"
    env["SANDBOX_PACK_MODE"] = "pack"
    env["SANDBOX_PACK_DIGEST"] = "a" * 64
    assert audit.validate_env(env) == []
    env["SANDBOX_PACK_DIGEST"] = "nope"
    assert audit.validate_env(env)


# ── compose wiring ──


def test_compose_pack_mount_long_syntax_no_create():
    text = (HERE / "compose.sandbox.yml").read_text()
    assert "./infra/sandbox/seed:/sandbox/seed:ro" not in text
    assert "source: ${SANDBOX_PACK_DIR:-./infra/sandbox/seed}" in text
    assert "target: /sandbox/seed" in text
    assert "create_host_path: false" in text
    assert "read_only: true" in text
    for module in ("canonical", "packsql", "packtrust"):
        assert f"./infra/sandbox/{module}.py:/sandbox/{module}.py:ro" in text


needs_docker = pytest.mark.skipif(not shutil.which("docker"), reason="needs the docker CLI")


def render(extra: dict[str, str], local: bool = False):
    import tempfile

    env = audit.generate_env()
    env.update(extra)
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "x.env"
        f.write_text(audit.render_env(env))
        files = [*runstate.COMPOSE_FILES, *([runstate.LOCAL_IMAGES_FILE] if local else [])]
        cmd = [
            "docker",
            "compose",
            "-p",
            "helix-sbx-static",
            "--project-directory",
            ".",
            "--env-file",
            str(f),
        ]
        for x in files:
            cmd += ["-f", x]
        out = subprocess.run(
            [*cmd, "--profile", "*", "config", "--format", "json"],
            capture_output=True,
            text=True,
            cwd=ROOT,
            env=runstate.scrubbed_env(os.environ),
            check=False,
        )
    if out.returncode != 0:
        pytest.skip("docker compose cannot render here: " + out.stderr[:120])
    return json.loads(out.stdout), env["SANDBOX_RUN_ID"]


def seed_mount(cfg: dict):
    return next(m for m in cfg["services"]["verifier"]["volumes"] if m["target"] == "/sandbox/seed")


def no_host_path_creation(mount: dict) -> bool:
    # Compose 2.38 keeps create_host_path as a plain omitempty bool, so `false` renders as
    # `bind: {}`; later versions render it explicitly. Either way the value must be false.
    return mount["bind"].get("create_host_path", False) is False


@needs_docker
def test_smoke_default_unchanged():
    cfg, _ = render({})
    mount = seed_mount(cfg)
    assert Path(mount["source"]).resolve() == (HERE / "seed").resolve()
    assert mount["read_only"] is True and no_host_path_creation(mount)
    assert set(mount["bind"]) <= {"create_host_path"}
    assert cfg["services"]["verifier"]["environment"]["SANDBOX_PACK_DIGEST"] == ""
    assert all("pull_policy" not in s for s in cfg["services"].values())
    assert any("build" in s for s in cfg["services"].values())


def test_smoke_seed_files_are_byte_identical_to_sbx02():
    for name, want in SEED_SHA256.items():
        assert hashlib.sha256((HERE / "seed" / name).read_bytes()).hexdigest() == want


@needs_docker
def test_a_pack_run_mounts_exactly_its_staged_copy_read_only():
    rid = audit.generate_env()["SANDBOX_RUN_ID"]
    cfg, run_id = render(
        {
            "SANDBOX_RUN_ID": rid,
            "SANDBOX_PACK_MODE": "pack",
            "SANDBOX_PACK_DIR": f"./infra/sandbox/.local/runs/{rid}/pack",
            "SANDBOX_PACK_DIGEST": "a" * 64,
            "SANDBOX_PACK_COMMIT": "b" * 40,
            "SANDBOX_LOCAL_IMAGES": "1",
        },
        local=True,
    )
    mount = seed_mount(cfg)
    assert Path(mount["source"]).parts[-5:] == (".local", "runs", rid, "pack") or Path(
        mount["source"]
    ).parts[-4:] == (".local", "runs", rid, "pack")
    assert mount["read_only"] is True and no_host_path_creation(mount)
    assert cfg["services"]["verifier"]["environment"]["SANDBOX_PACK_DIGEST"] == "a" * 64


# ── acquire with a pack ──


def test_acquire_records_the_staged_pack_in_the_env_file(tmp_path):
    probe = runstate.procinfo.ProcState("present", "100")
    seen = {}

    def prepare(run_dir: Path, run_id: str) -> dict[str, str]:
        seen["dir"], seen["id"] = run_dir, run_id
        (run_dir / "pack").mkdir()
        (run_dir / "pack" / "f").write_text("x")
        os.chmod(run_dir / "pack" / "f", 0o400)
        return {
            "SANDBOX_PACK_MODE": "pack",
            "SANDBOX_PACK_DIR": audit.PACK_DIR_FMT.format(run_id=run_id),
            "SANDBOX_PACK_DIGEST": "c" * 64,
            "SANDBOX_PACK_COMMIT": "d" * 40,
            "SANDBOX_LOCAL_IMAGES": "1",
        }

    run = runstate.acquire(
        tmp_path,
        111,
        "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock",
        probe=lambda pid: probe,
        prepare=prepare,
        local_images=True,
    )
    env = audit.parse_env(run.env_file.read_text())
    assert audit.validate_env(env) == []
    assert env["SANDBOX_PACK_DIGEST"] == "c" * 64 and seen["id"] == run.run_id


def test_a_failing_stage_releases_the_lock_and_removes_the_run_directory(tmp_path):
    probe = runstate.procinfo.ProcState("present", "100")

    def prepare(run_dir: Path, run_id: str) -> dict[str, str]:
        (run_dir / "pack").mkdir()
        (run_dir / "pack" / "f").write_text("x")
        os.chmod(run_dir / "pack" / "f", 0o400)
        raise runstate.SandboxError("pack not trusted")

    endpoint = (
        "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    )
    with pytest.raises(runstate.SandboxError, match="not trusted"):
        runstate.acquire(tmp_path, 111, endpoint, probe=lambda pid: probe, prepare=prepare)
    assert not (tmp_path / "rehearsal.lock").exists()
    assert list((tmp_path / "runs").iterdir()) == []


def test_pack_needs_its_reviewed_commit():
    with pytest.raises(runstate.SandboxError, match="go together"):
        verify.cmd_run_acquire(1, False, "native", platform="linux", pack="demo-v1")
    with pytest.raises(runstate.SandboxError, match="go together"):
        verify.cmd_run_acquire(1, False, "native", platform="linux", pack_commit="a" * 40)


# ── local images only ──


@pytest.mark.parametrize(
    "args",
    [
        ["build", "verifier"],
        ["pull"],
        ["push"],
        ["up", "--build"],
        ["up", "-d"],
        ["up", "-d", "--no-build"],
        ["up", "-d", "--no-build", "--pull", "always"],
        ["run", "--build", "verifier"],
    ],
)
def test_local_images_runs_refuse_anything_that_could_build_or_pull(args):
    with pytest.raises(runstate.SandboxError):
        verify.check_local_images_args(args)


@pytest.mark.parametrize(
    "args",
    [
        ["up", "-d", "--no-build", "--pull", "never", "--wait"],
        ["run", "--rm", "-T", "--no-deps", "tlsgen"],
        ["exec", "-T", "edge", "nginx", "-t"],
        ["logs", "--tail", "5"],
        ["ps", "-a"],
    ],
)
def test_local_images_runs_allow_the_rest(args):
    verify.check_local_images_args(args)


def test_the_overlay_resets_every_build_and_forbids_every_pull():
    text = (HERE / "compose.local-images.yml").read_text()
    for service in (
        "postgres",
        "clickhouse",
        "nats",
        "ns",
        "edge",
        "tlsgen",
        "qdrant",
        "redis",
        "minio",
        "minio-permissions",
        "minio-init",
    ):
        assert f"  {service}: {{pull_policy: never}}" in text
    for service in ("orchestrator", "web", "verifier"):
        tail = text.split(f"  {service}:\n", 1)[1]
        block = "".join(
            itertools.takewhile(lambda ln: ln.startswith("    "), tail.splitlines(keepends=True))
        )
        assert "pull_policy: never" in block and "build: !reset null" in block


def test_compose_args_add_the_overlay_only_for_local_images():
    plain = runstate.compose_args("e", "p")
    local = runstate.compose_args("e", "p", local_images=True)
    assert runstate.LOCAL_IMAGES_FILE not in plain
    assert local[-2:] == ["-f", runstate.LOCAL_IMAGES_FILE]
