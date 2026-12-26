"""Offline regression tests: endpoint validation, run ownership, owner liveness, serialized cleanup.

Docker is never invoked. Runners are fakes that record every command they are given, and
process liveness comes from an injected probe.
"""

import json
import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

import audit
import procinfo
import pytest
import runstate

WIN = sys.platform == "win32"
LOCAL_ENDPOINT = (
    "npipe:////./pipe/dockerDesktopLinuxEngine" if WIN else "unix:///var/run/docker.sock"
)
ALIVE = procinfo.ProcState("present", "100")
GONE = procinfo.ProcState("missing", None)
UNKNOWN = procinfo.ProcState("unknown", None)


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


class Probe:
    """Fake process table: pid -> state. Unknown pids are missing."""

    def __init__(self, table: dict[int, procinfo.ProcState] | None = None):
        self.table = table if table is not None else {111: ALIVE}
        self.calls: list[int] = []

    def __call__(self, pid: int) -> procinfo.ProcState:
        self.calls.append(pid)
        return self.table.get(pid, GONE)


def acquire(tmp_path, pid=111, probe=None, endpoint=LOCAL_ENDPOINT):
    return runstate.acquire(tmp_path / ".local", pid, endpoint, probe=probe or Probe({pid: ALIVE}))


def project_calls(fake: FakeDocker) -> list[list[str]]:
    return [c for c in fake.calls if c[:2] == ["docker", "compose"]]


# ── endpoint validation: only a local Windows named pipe (or a local unix socket off Windows) ──


@pytest.mark.parametrize(
    "endpoint",
    [
        "npipe:////./pipe/docker_engine",
        "npipe:////./pipe/dockerDesktopLinuxEngine",
        "npipe:////./pipe/my-engine.v2",
    ],
)
def test_windows_accepts_only_local_named_pipes(endpoint):
    assert runstate.validate_endpoint(endpoint, "win32") == endpoint


@pytest.mark.parametrize(
    "endpoint",
    [
        "npipe://./pipe/docker_engine",
        "npipe://server/pipe/docker_engine",
        "npipe:////server/pipe/docker_engine",
        "npipe:////./pipe/../docker_engine",
        "npipe:////./pipe/a/b",
        "npipe:////./pipe/",
        "npipe:////./pipe/x?y=1",
        "npipe:////./pipe/x#frag",
        "npipe://user@host/pipe/x",
        "npipe:////./pipe/x y",
        "npipe:////./pipe/x\\y",
        "npipe:////./PIPE/x/../../y",
        "unix:///var/run/docker.sock",
        "tcp://127.0.0.1:2375",
        "tcp://localhost:2375",
        "ssh://me@vps",
        "http://localhost:2375",
        "",
    ],
)
def test_windows_rejects_remote_pipes_and_everything_else(endpoint):
    with pytest.raises(runstate.SandboxError, match="local"):
        runstate.validate_endpoint(endpoint, "win32")


@pytest.mark.parametrize(
    "endpoint", ["unix:///var/run/docker.sock", "unix:///run/user/1000/docker.sock"]
)
def test_posix_accepts_only_absolute_local_unix_sockets(endpoint):
    assert runstate.validate_endpoint(endpoint, "linux") == endpoint


@pytest.mark.parametrize(
    "endpoint",
    [
        "unix://host/var/run/docker.sock",
        "unix://var/run/docker.sock",
        "unix:///var/run/../docker.sock",
        "unix:///var/run/docker.sock?x=1",
        "npipe:////./pipe/docker_engine",
        "tcp://127.0.0.1:2375",
        "fd://",
    ],
)
def test_posix_rejects_non_unix_and_malformed_sockets(endpoint):
    with pytest.raises(runstate.SandboxError, match="local"):
        runstate.validate_endpoint(endpoint, "linux")


def test_validation_happens_before_any_daemon_call_everywhere():
    for endpoint in ("tcp://localhost:2375", "npipe://server/pipe/x", "ssh://me@vps"):
        with pytest.raises(runstate.SandboxError):
            runstate.pinned_env({"PATH": "/bin"}, endpoint)
    fake = FakeDocker()
    with pytest.raises(runstate.SandboxError):
        runstate.resolve_endpoint({"DOCKER_HOST": "npipe://server/pipe/x"}, fake, "win32")
    assert fake.calls == []


# ── endpoint resolution follows the verified docker CLI 29.4.3 precedence ──


def test_docker_host_env_wins_over_any_context():
    fake = FakeDocker()
    env = {"DOCKER_HOST": "npipe:////./pipe/dockerDesktopLinuxEngine", "DOCKER_CONTEXT": "remote"}
    endpoint, source = runstate.resolve_endpoint(env, fake, "win32")
    assert (endpoint, source) == ("npipe:////./pipe/dockerDesktopLinuxEngine", "DOCKER_HOST")
    assert fake.calls == []


def test_context_is_resolved_through_docker_context_show():
    fake = FakeDocker(
        {
            "context show": "desktop-linux\n",
            "context inspect desktop-linux": "npipe:////./pipe/dockerDesktopLinuxEngine\n",
        }
    )
    got = runstate.resolve_endpoint({}, fake, "win32")
    assert got == ("npipe:////./pipe/dockerDesktopLinuxEngine", "context desktop-linux")
    assert [c[:3] for c in fake.calls] == [
        ["docker", "context", "show"],
        ["docker", "context", "inspect"],
    ]


def test_remote_context_is_rejected_and_makes_only_cli_side_calls():
    fake = FakeDocker({"context show": "prod\n", "context inspect prod": "ssh://root@vps\n"})
    with pytest.raises(runstate.SandboxError, match="not a local"):
        runstate.resolve_endpoint({"DOCKER_CONTEXT": "prod"}, fake, "win32")
    assert all(c[1] == "context" for c in fake.calls)


@pytest.mark.parametrize("host", ["tcp://10.0.0.5:2375", "ssh://me@vps", "fd://", "unknown"])
def test_non_local_docker_host_is_rejected_without_any_call(host):
    fake = FakeDocker()
    with pytest.raises(runstate.SandboxError, match="local"):
        runstate.resolve_endpoint({"DOCKER_HOST": host}, fake, "win32")
    assert fake.calls == []


def test_empty_context_endpoint_is_rejected():
    fake = FakeDocker({"context show": "x\n"})
    with pytest.raises(runstate.SandboxError, match="local"):
        runstate.resolve_endpoint({}, fake, "win32")


def run_cli(env: dict[str, str]):
    """Runs the real docker CLI's context commands (client side only, no daemon) with `env`."""
    import os

    merged = {**os.environ, **env}
    for gone in ("DOCKER_HOST", "DOCKER_CONTEXT"):
        if gone not in env:
            merged.pop(gone, None)
    return lambda cmd: subprocess.run(cmd, capture_output=True, text=True, env=merged, check=False)


@pytest.mark.skipif(not (WIN and shutil.which("docker")), reason="needs the Windows docker CLI")
@pytest.mark.parametrize(
    "env",
    [
        {},
        {"DOCKER_CONTEXT": "default"},
        {"DOCKER_HOST": "npipe:////./pipe/helixtest"},
        {"DOCKER_HOST": "npipe:////./pipe/helixtest", "DOCKER_CONTEXT": "desktop-linux"},
    ],
)
def test_resolution_matches_the_installed_docker_cli(env):
    runner = run_cli(env)
    shown = runner(["docker", "context", "show"]).stdout.strip()
    expected = runner(
        ["docker", "context", "inspect", shown, "--format", "{{.Endpoints.docker.Host}}"]
    ).stdout.strip()
    endpoint, _ = runstate.resolve_endpoint(env, runner, "win32")
    assert endpoint == expected


# ── environment pinning ──


def test_pinned_env_forces_one_endpoint_and_drops_overrides():
    env = {
        "PATH": "/bin",
        "DOCKER_HOST": "tcp://evil:2375",
        "DOCKER_CONTEXT": "remote",
        "DOCKER_TLS_VERIFY": "1",
        "DOCKER_CERT_PATH": "/c",
        "COMPOSE_FILE": "x.yml",
        "HELIX_PG_PASSWORD": "stale",
        "HELIX_TASKS_MAX_BYTES": "512",
        "SANDBOX_EDGE_LISTEN": "0.0.0.0",
    }
    assert runstate.pinned_env(env, LOCAL_ENDPOINT) == {
        "PATH": "/bin",
        "DOCKER_HOST": LOCAL_ENDPOINT,
    }


def test_scrubbed_env_drops_compose_sandbox_and_secret_inputs():
    src = {
        "PATH": "/bin",
        "COMPOSE_PROFILES": "unused",
        "HELIX_API_TOKEN": "t",
        "HELIX_HOLDOUT_UNLOCK": "1",
    }
    assert runstate.scrubbed_env(src) == {"PATH": "/bin"}


# ── compose version floor and subcommand parsing ──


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


# ── per-run ownership ──


def test_acquire_creates_private_run_with_fresh_valid_env_and_owner_identity(tmp_path):
    run = acquire(tmp_path)
    env = audit.parse_env(run.env_file.read_text())
    assert audit.validate_env(env) == []
    assert env["SANDBOX_RUN_ID"] == run.run_id
    assert runstate.project_name(run.run_id) == f"helix-sbx-{run.run_id}"
    owner = json.loads((run.env_file.parent / "owner.json").read_text())
    assert owner["token"] == run.token and owner["endpoint"] == LOCAL_ENDPOINT
    assert owner["owner_pid"] == 111 and owner["owner_start"] == "100"
    lock = runstate.read_lock(tmp_path / ".local")
    assert lock["run_id"] == run.run_id and lock["owner_start"] == "100"


@pytest.mark.parametrize("state", [GONE, UNKNOWN, procinfo.ProcState("present", None)])
def test_acquire_refuses_an_owner_it_cannot_identify_and_creates_nothing(tmp_path, state):
    with pytest.raises(runstate.SandboxError, match="identity"):
        runstate.acquire(tmp_path / ".local", 111, LOCAL_ENDPOINT, probe=Probe({111: state}))
    assert not (tmp_path / ".local").exists() or not list((tmp_path / ".local").glob("*"))


def test_acquire_validates_the_endpoint_itself(tmp_path):
    with pytest.raises(runstate.SandboxError, match="local"):
        runstate.acquire(tmp_path / ".local", 111, "tcp://evil:2375", probe=Probe())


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
            results.append(acquire(tmp_path))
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
    assert (
        runstate.cleanup_run(tmp_path / ".local", first.run_id, FakeDocker(), token=first.token)
        == []
    )
    second = acquire(tmp_path)
    assert runstate.project_name(first.run_id) != runstate.project_name(second.run_id)


# ── scoped cleanup with the token (the owner cleaning its own run) ──


def test_cleanup_removes_only_its_own_project_and_secrets(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    fake = FakeDocker()
    assert runstate.cleanup_run(local, run.run_id, fake, token=run.token) == []
    downs = project_calls(fake)
    assert len(downs) == 1 and downs[0][downs[0].index("-p") + 1] == runstate.project_name(
        run.run_id
    )
    assert downs[0][-2:] == ["down", "--remove-orphans"]
    assert "-v" not in downs[0] and "--volumes" not in downs[0]
    assert not run.env_file.exists() and runstate.read_lock(local) is None


def test_token_cleanup_works_while_the_owner_is_alive_and_never_probes(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    probe = Probe({111: ALIVE})
    assert runstate.cleanup_run(local, run.run_id, FakeDocker(), token=run.token, probe=probe) == []
    assert probe.calls == []


@pytest.mark.parametrize("state", [ALIVE, UNKNOWN, GONE])
def test_token_cleanup_ignores_liveness_entirely(tmp_path, state):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    assert (
        runstate.cleanup_run(
            local, run.run_id, FakeDocker(), token=run.token, probe=Probe({111: state})
        )
        == []
    )


def test_cleanup_with_wrong_token_or_other_run_deletes_nothing(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    for kwargs, run_id in (
        ({"token": "0" * 32}, run.run_id),
        ({"token": run.token}, "f" * 12),
        ({}, run.run_id),
        ({"token": "0" * 32, "recover": True}, run.run_id),
    ):
        fake = FakeDocker()
        errors = runstate.cleanup_run(local, run_id, fake, probe=Probe({111: GONE}), **kwargs)
        assert errors, kwargs
        assert fake.calls == [], "a refused cleanup must not touch docker"
    assert run.env_file.exists() and runstate.read_lock(local)["run_id"] == run.run_id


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
        acquire(tmp_path, pid=111)


def test_leftover_resources_after_down_are_a_cleanup_failure(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    key = "volume ls --format {{.Name}} --filter label=" + f"{runstate.RUN_LABEL}={run.run_id}"
    fake = FakeDocker({key: "vol1\n"})
    errors = runstate.cleanup_run(local, run.run_id, fake, token=run.token)
    assert any("vol1" in e for e in errors)
    assert runstate.read_lock(local) is not None and run.env_file.exists()


# ── recovery: owner liveness is decided here, never asserted by the caller ──


def test_recovery_has_no_caller_assertion_parameter(tmp_path):
    run = acquire(tmp_path)
    with pytest.raises(TypeError):
        runstate.cleanup_run(tmp_path / ".local", run.run_id, FakeDocker(), owner_dead=True)  # type: ignore[call-arg]


def test_recovery_proceeds_when_the_owner_process_is_gone(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    probe = Probe({111: GONE})
    assert runstate.cleanup_run(local, run.run_id, FakeDocker(), recover=True, probe=probe) == []
    assert probe.calls == [111] and runstate.read_lock(local) is None


def test_recovery_proceeds_when_the_pid_was_reused_by_a_different_process(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    reused = Probe({111: procinfo.ProcState("present", "999")})
    assert runstate.cleanup_run(local, run.run_id, FakeDocker(), recover=True, probe=reused) == []


def test_recovery_refuses_a_live_owner_and_touches_nothing(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    fake = FakeDocker()
    errors = runstate.cleanup_run(local, run.run_id, fake, recover=True, probe=Probe({111: ALIVE}))
    assert any("alive" in e for e in errors)
    assert fake.calls == [] and run.env_file.exists() and runstate.read_lock(local) is not None


@pytest.mark.parametrize(
    "state", [UNKNOWN, procinfo.ProcState("present", None)], ids=["unknown", "no-start-time"]
)
def test_recovery_is_conservative_when_liveness_is_ambiguous(tmp_path, state):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    fake = FakeDocker()
    errors = runstate.cleanup_run(local, run.run_id, fake, recover=True, probe=Probe({111: state}))
    assert any("cannot be established" in e for e in errors)
    assert fake.calls == [] and runstate.read_lock(local) is not None


@pytest.mark.parametrize("field", ["owner_pid", "owner_start"])
def test_recovery_refuses_when_the_recorded_owner_identity_is_missing_or_tampered(tmp_path, field):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    owner_path = run.env_file.parent / "owner.json"
    owner = json.loads(owner_path.read_text())
    owner[field] = None
    owner_path.write_text(json.dumps(owner))
    fake = FakeDocker()
    assert runstate.cleanup_run(local, run.run_id, fake, recover=True, probe=Probe({111: GONE}))
    assert fake.calls == []


def test_recovery_refuses_when_lock_and_owner_record_disagree(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    lock = runstate.read_lock(local)
    lock["owner_pid"] = 222
    (local / "rehearsal.lock").write_text(json.dumps(lock))
    fake = FakeDocker()
    errors = runstate.cleanup_run(
        local, run.run_id, fake, recover=True, probe=Probe({111: GONE, 222: GONE})
    )
    assert any("disagree" in e for e in errors) and fake.calls == []


def test_recovery_can_be_retried_after_a_failed_attempt(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    gone = Probe({111: GONE})
    assert runstate.cleanup_run(
        local, run.run_id, FakeDocker(fail={"compose -p"}), recover=True, probe=gone
    )
    assert runstate.cleanup_run(local, run.run_id, FakeDocker(), recover=True, probe=gone) == []
    assert runstate.read_lock(local) is None


# ── serialized cleanup ──


def test_a_second_cleanup_is_refused_while_one_is_in_progress(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    entered, release = threading.Event(), threading.Event()
    seen: list[list[str]] = []

    def slow(cmd):
        if cmd[:2] == ["docker", "compose"]:
            entered.set()
            assert release.wait(10)
        seen.append(list(cmd))
        return done()

    first: list[list[str]] = []
    t = threading.Thread(
        target=lambda: first.append(runstate.cleanup_run(local, run.run_id, slow, token=run.token))
    )
    t.start()
    assert entered.wait(10)
    second_docker = FakeDocker()
    errors = runstate.cleanup_run(
        local, run.run_id, second_docker, recover=True, probe=Probe({111: GONE})
    )
    assert any("in progress" in e for e in errors) and second_docker.calls == []
    release.set()
    t.join()
    assert first == [[]]
    assert sum(1 for c in seen if c[:2] == ["docker", "compose"]) == 1


def test_racing_recoveries_run_compose_down_exactly_once(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    downs: list[list[str]] = []
    gate = threading.Barrier(6)

    def runner(cmd):
        if cmd[:2] == ["docker", "compose"]:
            downs.append(list(cmd))
        return done()

    outcomes: list[list[str]] = []

    def attempt() -> None:
        gate.wait()
        outcomes.append(
            runstate.cleanup_run(local, run.run_id, runner, recover=True, probe=Probe({111: GONE}))
        )

    threads = [threading.Thread(target=attempt) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(downs) == 1
    assert sum(1 for o in outcomes if o == []) == 1
    assert runstate.read_lock(local) is None


def test_the_cleanup_guard_excludes_other_processes_and_releases_on_exit(tmp_path):
    local = tmp_path / ".local"
    code = (
        "import sys, pathlib, runstate\n"
        "with runstate.cleanup_guard(pathlib.Path(sys.argv[1])):\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(local)],
        cwd=Path(__file__).parent,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(runstate.SandboxError, match="in progress"):
            with runstate.cleanup_guard(local):
                pass
    finally:
        child.stdin.write("\n")
        child.stdin.flush()
        child.wait(timeout=20)
    with runstate.cleanup_guard(local):
        pass


def test_the_cleanup_guard_is_not_reentrant(tmp_path):
    local = tmp_path / ".local"
    with runstate.cleanup_guard(local):
        with pytest.raises(runstate.SandboxError, match="in progress"):
            with runstate.cleanup_guard(local):
                pass


def test_pin_is_read_from_the_run_not_re_resolved(tmp_path):
    run = acquire(tmp_path)
    assert runstate.pinned_endpoint(run.env_file) == LOCAL_ENDPOINT
    assert runstate.pinned_endpoint(tmp_path / "no-owner" / "sandbox.env") is None


# ── owner identity records must be well formed, even when both records agree ──


def tamper(run, local, **changes):
    owner_path = run.env_file.parent / "owner.json"
    owner = json.loads(owner_path.read_text())
    lock = runstate.read_lock(local)
    for key, value in changes.items():
        owner[key] = value
        lock[key] = value
    owner_path.write_text(json.dumps(owner))
    (local / "rehearsal.lock").write_text(json.dumps(lock))


BAD_STARTS = [
    100,
    1.5,
    True,
    False,
    None,
    "",
    "   ",
    ["100"],
    {"t": 100},
    "a" * 65,
    "100\n",
    "10\x000",
]


@pytest.mark.parametrize("start", BAD_STARTS, ids=repr)
def test_recovery_refuses_a_malformed_start_token_even_when_both_records_match(tmp_path, start):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    tamper(run, local, owner_start=start)
    fake = FakeDocker()
    for state in (GONE, ALIVE, procinfo.ProcState("present", str(start))):
        errors = runstate.cleanup_run(
            local, run.run_id, fake, recover=True, probe=Probe({111: state})
        )
        assert any("malformed" in e for e in errors), (start, state, errors)
    assert fake.calls == [] and runstate.read_lock(local) is not None


@pytest.mark.parametrize("pid", ["111", True, 0, -5, 1.0, None, [111]], ids=repr)
def test_recovery_refuses_a_malformed_pid_even_when_both_records_match(tmp_path, pid):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    tamper(run, local, owner_pid=pid)
    fake = FakeDocker()
    errors = runstate.cleanup_run(local, run.run_id, fake, recover=True, probe=Probe({111: GONE}))
    assert any("malformed" in e for e in errors) and fake.calls == []


@pytest.mark.parametrize("which", ["lock", "owner"])
def test_a_malformed_token_in_only_one_record_is_refused_too(tmp_path, which):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    if which == "lock":
        lock = runstate.read_lock(local)
        lock["owner_start"] = 100
        (local / "rehearsal.lock").write_text(json.dumps(lock))
    else:
        owner_path = run.env_file.parent / "owner.json"
        owner = json.loads(owner_path.read_text())
        owner["owner_start"] = ["100"]
        owner_path.write_text(json.dumps(owner))
    fake = FakeDocker()
    errors = runstate.cleanup_run(local, run.run_id, fake, recover=True, probe=Probe({111: GONE}))
    assert any("malformed" in e for e in errors) and fake.calls == []


@pytest.mark.parametrize(
    "token", ["100", "a1b2", "Fri Dec 19 20:00:00 2026", "1766192400123456789"]
)
def test_well_formed_start_tokens_still_recover(tmp_path, token):
    local = tmp_path / ".local"
    probe = Probe({111: procinfo.ProcState("present", token)})
    run = runstate.acquire(local, 111, LOCAL_ENDPOINT, probe=probe)
    gone = Probe({111: GONE})
    assert runstate.cleanup_run(local, run.run_id, FakeDocker(), recover=True, probe=gone) == []


@pytest.mark.parametrize("token", [None, "", "  ", "x" * 65, "bad\ntoken"])
def test_acquire_never_writes_a_malformed_start_token(tmp_path, token):
    probe = Probe({111: procinfo.ProcState("present", token)})
    with pytest.raises(runstate.SandboxError, match="identity"):
        runstate.acquire(tmp_path / ".local", 111, LOCAL_ENDPOINT, probe=probe)
    assert not (tmp_path / ".local" / "rehearsal.lock").exists()


# ── owned volumes that only profile services reference are removed too ──


class Daemon:
    """Stateful fake docker: resources carry labels (a volume's or network's id is its name).
    `compose down` removes only containers and networks listed in `down_removes`, never a
    volume (there is no -v), and then adds `after_down`; `volume rm` / `network rm` really
    remove; `ls` honours `--filter label=` and `--filter name=` (substring, like docker)."""

    def __init__(
        self,
        resources: dict[str, dict[str, set[str]]],
        down_removes=(),
        rm_fails=(),
        after_down=None,
    ):
        self.resources = {k: dict(v) for k, v in resources.items()}  # kind -> id -> labels
        self.down_removes, self.rm_fails = set(down_removes), set(rm_fails)
        self.after_down = after_down or {}
        self.calls: list[list[str]] = []

    def __call__(self, cmd):
        cmd = list(cmd)
        self.calls.append(cmd)
        if cmd[:2] == ["docker", "compose"]:
            assert "-v" not in cmd and "--volumes" not in cmd, (
                "compose down must not delete volumes"
            )
            for kind in ("ps", "network"):
                for rid in list(self.resources[kind]):
                    if rid in self.down_removes:
                        del self.resources[kind][rid]
            for kind, added in self.after_down.items():
                self.resources[kind].update(added)
            return done()
        kind = {"ps": "ps", "volume": "volume", "network": "network"}[cmd[1]]
        if cmd[2] == "rm" or (cmd[1] in ("volume", "network") and cmd[2] == "rm"):
            rid = cmd[3]
            if rid in self.rm_fails:
                return done(rc=1, stderr="volume is in use")
            self.resources[kind].pop(rid, None)
            return done()
        filters = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--filter"]
        wanted = {f[len("label=") :] for f in filters if f.startswith("label=")}
        names = [f[len("name=") :] for f in filters if f.startswith("name=")]
        ids = [
            rid
            for rid, labels in self.resources[kind].items()
            if wanted <= labels and all(n in rid for n in names)
        ]
        return done("\n".join(ids) + "\n" if ids else "")

    def removed(self, kind: str) -> list[str]:
        return [c[3] for c in self.calls if c[1:3] == [kind, "rm"]]


def owned_labels(run) -> set[str]:
    return {
        f"{runstate.RUN_LABEL}={run.run_id}",
        f"{runstate.PROJECT_LABEL}={runstate.project_name(run.run_id)}",
    }


def test_compose_down_enables_every_profile_so_profile_only_volumes_go_too(tmp_path):
    run = acquire(tmp_path)
    daemon = Daemon({"ps": {}, "volume": {}, "network": {}})
    assert runstate.cleanup_run(tmp_path / ".local", run.run_id, daemon, token=run.token) == []
    down = project_calls_of(daemon)[0]
    assert down[down.index("--profile") + 1] == "*"
    assert down.index("--profile") < down.index("down")
    assert down[-2:] == ["down", "--remove-orphans"]
    assert "-v" not in down and "--volumes" not in down


def project_calls_of(daemon: Daemon) -> list[list[str]]:
    return [c for c in daemon.calls if c[:2] == ["docker", "compose"]]


def test_owned_volumes_are_removed_by_exact_name_after_a_down_that_keeps_them(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    mine = owned_labels(run)
    daemon = Daemon({"ps": {}, "volume": {"tls_ca": mine, "tls_edge": mine}, "network": {}})
    assert runstate.cleanup_run(local, run.run_id, daemon, token=run.token) == []
    assert daemon.removed("volume") == ["tls_ca", "tls_edge"]
    assert daemon.resources["volume"] == {}
    assert runstate.read_lock(local) is None and not run.env_file.exists()


def test_recovery_also_removes_an_owned_leftover_volume(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    daemon = Daemon({"ps": {}, "volume": {"tls_ca": owned_labels(run)}, "network": {}})
    errors = runstate.cleanup_run(local, run.run_id, daemon, recover=True, probe=Probe({111: GONE}))
    assert errors == [] and daemon.removed("volume") == ["tls_ca"]


def test_an_owned_leftover_network_is_removed_too(tmp_path):
    run = acquire(tmp_path)
    daemon = Daemon({"ps": {}, "volume": {}, "network": {"datastores": owned_labels(run)}})
    assert runstate.cleanup_run(tmp_path / ".local", run.run_id, daemon, token=run.token) == []
    assert daemon.removed("network") == ["datastores"]


def test_foreign_project_resources_are_still_refused_and_never_removed(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    project_only = {f"{runstate.PROJECT_LABEL}={runstate.project_name(run.run_id)}"}
    daemon = Daemon(
        {"ps": {}, "volume": {"tls_ca": owned_labels(run), "stray": project_only}, "network": {}}
    )
    errors = runstate.cleanup_run(local, run.run_id, daemon, token=run.token)
    assert any("stray" in e for e in errors)
    assert project_calls_of(daemon) == [] and daemon.removed("volume") == []
    assert runstate.read_lock(local) is not None


def test_a_resource_with_only_the_run_label_is_never_removed_after_down(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    run_only = {f"{runstate.RUN_LABEL}={run.run_id}"}
    daemon = Daemon({"ps": {}, "volume": {"half": run_only}, "network": {}})
    errors = runstate.cleanup_run(local, run.run_id, daemon, token=run.token)
    assert any("half" in e for e in errors) and daemon.removed("volume") == []
    assert runstate.read_lock(local) is not None and run.env_file.exists()


def test_an_unremovable_owned_volume_is_a_surfaced_failure_that_keeps_the_lock(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    daemon = Daemon({"ps": {}, "volume": {"tls_ca": owned_labels(run)}, "network": {}},
                    rm_fails={"tls_ca"})  # fmt: skip
    errors = runstate.cleanup_run(local, run.run_id, daemon, token=run.token)
    assert any("tls_ca" in e for e in errors)
    assert runstate.read_lock(local) is not None
    assert json.loads((run.env_file.parent / "owner.json").read_text())["state"] == "cleanup-failed"


def test_an_owned_container_is_never_force_removed_only_reported(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    daemon = Daemon({"ps": {"c1": owned_labels(run)}, "volume": {}, "network": {}})
    errors = runstate.cleanup_run(local, run.run_id, daemon, token=run.token)
    assert any("c1" in e for e in errors)
    assert not [c for c in daemon.calls if c[1] in ("rm", "kill", "stop")]


# ── volumes are deleted only by explicit, matched project+run label validation ──


def configured(run, name: str) -> str:
    return f"{runstate.project_name(run.run_id)}_{name}"


def test_a_volume_at_a_configured_name_with_neither_label_is_never_deleted(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    name = configured(run, "tls_ca")
    daemon = Daemon({"ps": {}, "volume": {name: set()}, "network": {}})
    errors = runstate.cleanup_run(local, run.run_id, daemon, token=run.token)
    assert any(name in e and "labels" in e for e in errors), errors
    assert daemon.removed("volume") == []
    assert project_calls_of(daemon) == [], "compose down must not run next to a foreign volume"
    assert name in daemon.resources["volume"]
    assert runstate.read_lock(local) is not None and run.env_file.exists()


@pytest.mark.parametrize("which", ["run", "project", "other"])
def test_a_configured_name_with_the_wrong_or_partial_labels_is_never_deleted(tmp_path, which):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    name = configured(run, "tls_edge")
    labels = {
        "run": {f"{runstate.RUN_LABEL}={run.run_id}"},
        "project": {f"{runstate.PROJECT_LABEL}={runstate.project_name(run.run_id)}"},
        "other": {f"{runstate.RUN_LABEL}=ffffffffffff", f"{runstate.PROJECT_LABEL}=elsewhere"},
    }[which]
    daemon = Daemon({"ps": {}, "volume": {name: labels}, "network": {}})
    errors = runstate.cleanup_run(local, run.run_id, daemon, token=run.token)
    assert errors and daemon.removed("volume") == [] and name in daemon.resources["volume"]


def test_an_unlabelled_volume_that_appears_during_cleanup_is_reported_not_deleted(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    mine = owned_labels(run)
    name = configured(run, "tls_ca")
    daemon = Daemon(
        {"ps": {}, "volume": {configured(run, "tls_edge"): mine}, "network": {}},
        after_down={"volume": {name: set()}},
    )
    errors = runstate.cleanup_run(local, run.run_id, daemon, token=run.token)
    assert any(name in e for e in errors)
    assert daemon.removed("volume") == [configured(run, "tls_edge")]
    assert name in daemon.resources["volume"] and runstate.read_lock(local) is not None


def test_an_unlabelled_network_at_a_configured_name_is_refused_too(tmp_path):
    run = acquire(tmp_path)
    name = configured(run, "datastores")
    daemon = Daemon({"ps": {}, "volume": {}, "network": {name: set()}})
    errors = runstate.cleanup_run(tmp_path / ".local", run.run_id, daemon, token=run.token)
    assert any(name in e for e in errors)
    assert project_calls_of(daemon) == [] and daemon.removed("network") == []


def test_volumes_of_another_run_with_a_similar_name_are_not_ours(tmp_path):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    other = Daemon(
        {
            "ps": {},
            "volume": {
                configured(run, "tls_ca"): owned_labels(run),
                "helix-sbx-ffffffffffff_tls_ca": {f"{runstate.RUN_LABEL}=ffffffffffff"},
                "unrelated": set(),
            },
            "network": {},
        }
    )
    assert runstate.cleanup_run(local, run.run_id, other, token=run.token) == []
    assert other.removed("volume") == [configured(run, "tls_ca")]
    assert set(other.resources["volume"]) == {"helix-sbx-ffffffffffff_tls_ca", "unrelated"}


def test_removal_of_owned_volumes_names_each_volume_explicitly(tmp_path):
    run = acquire(tmp_path)
    mine = owned_labels(run)
    names = [configured(run, n) for n in ("postgres_data", "tls_ca", "tls_edge")]
    daemon = Daemon({"ps": {}, "volume": {n: mine for n in names}, "network": {}})
    assert runstate.cleanup_run(tmp_path / ".local", run.run_id, daemon, token=run.token) == []
    rm_calls = [c for c in daemon.calls if c[1:3] == ["volume", "rm"]]
    assert rm_calls == [["docker", "volume", "rm", n] for n in sorted(names)]


# ── the pid must fit a Windows DWORD, in both owner records, before anything probes it ──


@pytest.mark.parametrize("pid", [2**32, 2**32 + 111, 2**63, 2**64 + 111, 2**200])
def test_matching_records_with_an_out_of_range_pid_are_malformed_and_never_probed(tmp_path, pid):
    local = tmp_path / ".local"
    run = acquire(tmp_path)
    tamper(run, local, owner_pid=pid)
    probe = Probe({111: ALIVE, pid: ALIVE, pid & 0xFFFFFFFF: ALIVE})
    fake = FakeDocker()
    errors = runstate.cleanup_run(local, run.run_id, fake, recover=True, probe=probe)
    assert any("malformed" in e for e in errors)
    assert probe.calls == [] and fake.calls == []


def test_acquire_rejects_an_out_of_range_owner_pid_before_probing(tmp_path):
    probe = Probe({111: ALIVE})
    with pytest.raises(runstate.SandboxError, match="identity"):
        runstate.acquire(tmp_path / ".local", 2**32 + 111, LOCAL_ENDPOINT, probe=probe)
    assert probe.calls == [] and not (tmp_path / ".local" / "rehearsal.lock").exists()


def test_the_largest_dword_pid_is_still_a_well_formed_record():
    assert runstate.valid_pid(procinfo.MAX_PID)
    assert not runstate.valid_pid(procinfo.MAX_PID + 1)
