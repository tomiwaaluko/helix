"""Offline regression tests: run ownership, scoped cleanup and Docker endpoint pinning.

Docker is never invoked. Runners are fakes that record every command they are given.
"""

import json
import subprocess
import threading
from collections.abc import Sequence

import audit
import pytest
import runstate


def done(stdout: str = "", rc: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout, stderr)


class FakeDocker:
    """Answers docker CLI calls from a table and records them all."""

    def __init__(self, answers: dict[str, str] | None = None, fail: set[str] | None = None):
        self.calls: list[list[str]] = []
        self.answers = answers or {}
        self.fail = fail or set()

    def __call__(self, cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        joined = " ".join(cmd)
        for needle in self.fail:
            if needle in joined:
                return done(rc=1, stderr="boom")
        for needle, out in self.answers.items():
            if needle in joined:
                return done(out)
        return done()


# ── Docker endpoint resolution and pinning ──


def test_docker_host_env_wins_over_any_context():
    fake = FakeDocker()
    env = {"DOCKER_HOST": "npipe:////./pipe/dockerDesktopLinuxEngine", "DOCKER_CONTEXT": "remote"}
    endpoint, source = runstate.resolve_endpoint(env, fake)
    assert endpoint == "npipe:////./pipe/dockerDesktopLinuxEngine"
    assert source == "DOCKER_HOST"
    assert fake.calls == []


def test_context_is_resolved_through_docker_context_show():
    fake = FakeDocker(
        {"context show": "desktop-linux\n", "context inspect desktop-linux": "unix:///d.sock\n"}
    )
    assert runstate.resolve_endpoint({}, fake) == ("unix:///d.sock", "context desktop-linux")
    assert [c[:3] for c in fake.calls] == [
        ["docker", "context", "show"],
        ["docker", "context", "inspect"],
    ]


@pytest.mark.parametrize(
    "host", ["tcp://10.0.0.5:2375", "tcp://localhost:2375", "ssh://me@vps", "fd://", "", "unknown"]
)
def test_non_local_docker_host_is_rejected_before_any_docker_call(host):
    fake = FakeDocker()
    with pytest.raises(runstate.SandboxError, match="local"):
        runstate.resolve_endpoint({"DOCKER_HOST": host} if host else {}, fake_with(host, fake))
    assert not any(c[1] in ("info", "ps", "compose", "volume", "network") for c in fake.calls)


def fake_with(host: str, fake: FakeDocker) -> FakeDocker:
    if not host:
        fake.answers = {"context show": "x\n", "context inspect x": "\n"}
    return fake


def test_remote_context_is_rejected_and_makes_no_daemon_call():
    fake = FakeDocker({"context show": "prod\n", "context inspect prod": "ssh://root@vps\n"})
    with pytest.raises(runstate.SandboxError, match="not a local"):
        runstate.resolve_endpoint({"DOCKER_CONTEXT": "prod"}, fake)
    assert all(c[1] == "context" for c in fake.calls)


def test_pinned_env_forces_one_endpoint_and_drops_overrides():
    env = {
        "PATH": "/bin",
        "DOCKER_HOST": "tcp://evil:2375",
        "DOCKER_CONTEXT": "remote",
        "DOCKER_TLS_VERIFY": "1",
        "DOCKER_CERT_PATH": "/c",
        "COMPOSE_FILE": "x.yml",
        "HELIX_PG_PASSWORD": "stale",
        "SANDBOX_EDGE_LISTEN": "0.0.0.0",
    }
    out = runstate.pinned_env(env, "unix:///d.sock")
    assert out == {"PATH": "/bin", "DOCKER_HOST": "unix:///d.sock"}


def test_scrubbed_env_drops_compose_sandbox_and_secret_inputs():
    src = {
        "PATH": "/bin",
        "COMPOSE_PROFILES": "unused",
        "HELIX_API_TOKEN": "t",
        "HELIX_HOLDOUT_UNLOCK": "1",
    }
    assert runstate.scrubbed_env(src) == {"PATH": "/bin"}


# ── compose version floor ──


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("2.24.3", False),
        ("2.24.4", True),
        ("2.24.4-desktop.1", True),
        ("v2.25.0", True),
        ("5.1.3", True),
        ("2.23.9", False),
        ("", False),
    ],
)
def test_compose_minimum_is_2_24_4(text, ok):
    assert runstate.compose_meets_minimum(text) is ok
    assert runstate.MIN_COMPOSE == (2, 24, 4)


# ── per-run ownership ──


def acquire(tmp_path, pid=111):
    return runstate.acquire(tmp_path / ".local", pid, "unix:///d.sock")


def test_acquire_creates_private_run_with_fresh_valid_env(tmp_path):
    run = acquire(tmp_path)
    env = audit.parse_env(run.env_file.read_text())
    assert audit.validate_env(env) == []
    assert env["SANDBOX_RUN_ID"] == run.run_id
    assert runstate.project_name(run.run_id) == f"helix-sbx-{run.run_id}"
    owner = json.loads((run.env_file.parent / "owner.json").read_text())
    assert (
        owner["token"] == run.token
        and owner["endpoint"] == "unix:///d.sock"
        and owner["owner_pid"] == 111
    )
    assert runstate.read_lock(tmp_path / ".local")["run_id"] == run.run_id


def test_second_acquire_is_refused_and_leaves_the_first_run_untouched(tmp_path):
    first = acquire(tmp_path, pid=1)
    before = first.env_file.read_text()
    with pytest.raises(runstate.SandboxError, match=first.run_id):
        acquire(tmp_path, pid=2)
    assert first.env_file.read_text() == before
    assert runstate.read_lock(tmp_path / ".local")["owner_pid"] == 1
    assert len(list((tmp_path / ".local" / "runs").iterdir())) == 1


def test_concurrent_acquire_has_exactly_one_winner(tmp_path):
    results: list[object] = []

    def go() -> None:
        try:
            results.append(runstate.acquire(tmp_path / ".local", 1, "unix:///d.sock"))
        except runstate.SandboxError as e:
            results.append(e)

    threads = [threading.Thread(target=go) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(isinstance(r, runstate.Run) for r in results) == 1
    assert sum(isinstance(r, runstate.SandboxError) for r in results) == 11


def test_unique_project_and_labels_per_run(tmp_path):
    first = acquire(tmp_path)
    runstate.cleanup_run(tmp_path / ".local", first.run_id, FakeDocker(), token=first.token)
    second = acquire(tmp_path)
    assert first.run_id != second.run_id
    assert runstate.project_name(first.run_id) != runstate.project_name(second.run_id)


# ── scoped cleanup ──


def project_calls(fake: FakeDocker) -> list[list[str]]:
    return [c for c in fake.calls if c[:2] == ["docker", "compose"]]


def test_cleanup_removes_only_its_own_project_and_secrets(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    fake = FakeDocker()
    assert runstate.cleanup_run(local, run.run_id, fake, token=run.token) == []
    downs = project_calls(fake)
    assert len(downs) == 1 and downs[0][downs[0].index("-p") + 1] == runstate.project_name(
        run.run_id
    )
    assert downs[0][-3:] == ["down", "-v", "--remove-orphans"]
    assert not run.env_file.exists() and runstate.read_lock(local) is None


def test_cleanup_with_wrong_token_or_other_run_deletes_nothing(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    for kwargs, run_id in (
        ({"token": "0" * 32}, run.run_id),
        ({"token": run.token}, "f" * 12),
        ({}, run.run_id),
    ):
        fake = FakeDocker()
        errors = runstate.cleanup_run(local, run_id, fake, **kwargs)
        assert errors, kwargs
        assert fake.calls == [], "a refused cleanup must not touch docker"
    assert run.env_file.exists() and runstate.read_lock(local)["run_id"] == run.run_id


def test_owner_dead_flag_allows_cleanup_of_the_lock_holder_only(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    assert runstate.cleanup_run(local, "e" * 12, FakeDocker(), owner_dead=True)
    assert runstate.cleanup_run(local, run.run_id, FakeDocker(), owner_dead=True) == []


def test_foreign_resources_in_the_project_are_never_deleted(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    proj = runstate.project_name(run.run_id)
    fake = FakeDocker(
        {
            f"label=com.docker.compose.project={proj}": "aaa\nbbb\n",
            f"label={runstate.RUN_LABEL}={run.run_id}": "aaa\n",
        }
    )
    errors = runstate.cleanup_run(local, run.run_id, fake, token=run.token)
    assert any("bbb" in e for e in errors)
    assert project_calls(fake) == [], "compose down must not run when foreign resources exist"
    assert runstate.read_lock(local) is not None


def test_failed_compose_down_is_surfaced_and_keeps_ownership(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    errors = runstate.cleanup_run(
        local, run.run_id, FakeDocker(fail={"compose -p"}), token=run.token
    )
    assert any("down" in e for e in errors)
    assert runstate.read_lock(local)["run_id"] == run.run_id
    assert json.loads((run.env_file.parent / "owner.json").read_text())["state"] == "cleanup-failed"
    with pytest.raises(runstate.SandboxError):
        acquire(tmp_path)


def test_leftover_resources_after_down_are_a_cleanup_failure(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    fake = FakeDocker({f"volume ls -q --filter label={runstate.RUN_LABEL}={run.run_id}": "vol1\n"})
    errors = runstate.cleanup_run(local, run.run_id, fake, token=run.token)
    assert any("vol1" in e for e in errors)
    assert runstate.read_lock(local) is not None and run.env_file.exists()


def test_cleanup_can_be_retried_after_a_failure(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    assert runstate.cleanup_run(local, run.run_id, FakeDocker(fail={"compose -p"}), token=run.token)
    assert runstate.cleanup_run(local, run.run_id, FakeDocker(), owner_dead=True) == []
    assert runstate.read_lock(local) is None
    assert acquire(tmp_path).run_id != run.run_id


def test_pin_is_read_from_the_run_not_re_resolved(tmp_path):
    run = acquire(tmp_path)
    assert runstate.pinned_endpoint(run.env_file) == "unix:///d.sock"
    assert runstate.pinned_endpoint(tmp_path / "no-owner" / "sandbox.env") is None


@pytest.mark.parametrize(
    ("args", "sub"),
    [
        (["config", "--format", "json"], "config"),
        (["--profile", "*", "config"], "config"),
        (["--profile", "unused", "up", "-d"], "up"),
        (["-f", "x.yml", "ps"], "ps"),
        (["--build"], ""),
        ([], ""),
    ],
)
def test_compose_subcommand_skips_global_flags(args, sub):
    assert runstate.compose_subcommand(args) == sub
