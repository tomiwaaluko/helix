"""Local-images runs accept only the supported compose command shapes; one seed per run."""

import json
import subprocess
import tempfile
from pathlib import Path

import audit
import pytest
import runstate
import verify
from test_local_images import sbx_calls

HERE = Path(__file__).parent

GOOD = [
    ["up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "600"],
    ["run", "--rm", "-T", "--no-deps", "tlsgen"],
    ["run", "--rm", "-T", "--no-deps", "verifier", "seed"],
    ["run", "--rm", "-T", "--no-deps", "verifier", "live", "--phases", "main"],
    ["exec", "-T", "edge", "nginx", "-t"],
    ["stop", "orchestrator"],
    ["logs", "--no-color", "--tail", "120"],
    ["logs", "--no-color", "--tail", "120", "web"],
    ["ps", "-a", "--format", "json"],
    ["config", "--format", "json"],
    ["config", "--quiet"],
    ["--profile", "*", "config", "--format", "json"],
    ["--profile", "tools", "--profile", "verify", "config", "--format", "json"],
    ["version"],
]

BAD = [
    # up: both flags, exactly once, nothing else
    ["up", "-d"],
    ["up", "-d", "--no-build"],
    ["up", "-d", "--pull", "never"],
    ["up", "-d", "--no-build", "--pull", "always"],
    ["up", "-d", "--no-build", "--pull", "missing"],
    ["up", "-d", "--no-build", "--pull", "never", "--pull", "always"],
    ["up", "-d", "--no-build", "--pull", "always", "--pull", "never"],
    ["up", "-d", "--no-build", "--no-build", "--pull", "never"],
    ["up", "-d", "--no-build", "--pull=always"],
    ["up", "-d", "--pull=never", "--no-build"],
    ["up", "-d", "--no-build", "--pull", "never", "--build"],
    ["up", "-d", "--no-build", "--pull", "never", "--force-recreate"],
    ["up", "-d", "--no-build", "--pull", "never", "--scale", "web=2"],
    ["up", "-d", "--no-build", "--pull", "never", "postgres"],
    ["up", "-d", "--no-build", "--pull", "never", "--wait-timeout", "soon"],
    ["up", "-d", "--no-build", "--pull", "never", "--wait-timeout"],
    ["up", "--no-build", "--pull"],
    # run: only the two one-off services, only the known flags
    ["run"],
    ["run", "--rm", "-T", "--no-deps", "web"],
    ["run", "--rm", "-T", "--no-deps"],
    ["run", "--pull", "always", "verifier", "seed"],
    ["run", "--build", "verifier"],
    ["run", "--rm", "--entrypoint", "sh", "verifier"],
    ["run", "--rm", "--service-ports", "verifier", "seed"],
    ["run", "--rm", "-v", "/:/host", "verifier", "seed"],
    ["run", "--rm", "-e", "X=1", "verifier", "seed"],
    ["run", "--rm", "--rm", "verifier", "seed"],
    ["run", "-d", "verifier", "seed"],
    # other subcommands
    ["build"],
    ["build", "verifier"],
    ["pull"],
    ["push"],
    ["create"],
    ["start"],
    ["restart"],
    ["down"],
    ["rm"],
    ["watch"],
    ["cp"],
    ["commit"],
    ["images"],
    ["exec", "--privileged", "edge", "sh"],
    ["exec", "-T"],
    ["exec", "-T", "unknown-service", "sh"],
    ["stop"],
    ["stop", "unknown-service"],
    ["logs", "--follow"],
    ["ps", "--all"],
    ["config", "--no-interpolate"],
    ["config", "extra-positional"],
    # global options
    ["-f", "evil.yml", "config"],
    ["--env-file", "/etc/passwd", "config"],
    ["--project-directory", "/", "config"],
    ["--profile"],
    ["--ansi", "never", "config"],
    ["--dry-run", "up", "-d", "--no-build", "--pull", "never"],
    [],
    ["-d"],
]


@pytest.mark.parametrize("args", GOOD, ids=lambda a: " ".join(a))
def test_supported_shapes_are_accepted(args):
    verify.check_local_images_args(args)


@pytest.mark.parametrize("args", BAD, ids=lambda a: " ".join(a) or "empty")
def test_every_other_shape_is_refused(args):
    with pytest.raises(runstate.SandboxError):
        verify.check_local_images_args(args)


def test_every_call_the_script_makes_is_a_supported_shape():
    for call in sbx_calls(local=True):
        verify.check_local_images_args(call)
    assert len(sbx_calls(local=True)) >= 8


# ── effective policy ──


def service(policy: str | None = "never", build: bool = False) -> dict:
    svc: dict = {"image": "x:1"}
    if policy:
        svc["pull_policy"] = policy
    if build:
        svc["build"] = {"context": "."}
    return svc


@pytest.fixture
def env_files(tmp_path):
    def make(local: bool, pack: bool = False):
        env = audit.generate_env()
        if local:
            env["SANDBOX_LOCAL_IMAGES"] = "1"
        if pack:
            rid = env["SANDBOX_RUN_ID"]
            env.update(
                {
                    "SANDBOX_PACK_MODE": "pack",
                    "SANDBOX_PACK_DIR": f"./infra/sandbox/.local/runs/{rid}/pack",
                    "SANDBOX_PACK_DIGEST": "a" * 64,
                    "SANDBOX_PACK_COMMIT": "b" * 40,
                }
            )
        run_dir = Path(tempfile.mkdtemp(dir=tmp_path))
        (run_dir / "sandbox.env").write_text(audit.render_env(env))
        (run_dir / "owner.json").write_text(json.dumps({"endpoint": "unix:///var/run/docker.sock"}))
        return run_dir / "sandbox.env"

    return make


class Daemonless:
    """Stands in for subprocess.run: answers `config` with a chosen effective config."""

    def __init__(self, services: dict) -> None:
        self.services, self.calls = services, []

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        out = json.dumps({"services": self.services}) if "config" in cmd else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")


def patch(monkeypatch, services: dict) -> Daemonless:
    fake = Daemonless(services)
    monkeypatch.setattr(verify.subprocess, "run", fake)
    monkeypatch.setattr(runstate, "validate_endpoint", lambda e, p=None: e)
    return fake


@pytest.mark.parametrize(
    "sub", [["up", "-d", "--no-build", "--pull", "never"], ["run", "--rm", "verifier", "seed"]]
)
def test_run_and_up_check_the_effective_policy_before_starting_anything(
    monkeypatch, env_files, sub
):
    env_file = env_files(True)
    for bad in (
        {"a": service("always")},
        {"a": service(None)},
        {"a": service("missing")},
        {"a": service("never"), "b": service("never", build=True)},
        {"a": service("build")},
    ):
        fake = patch(monkeypatch, bad)
        with pytest.raises(runstate.SandboxError, match="effective"):
            verify.run_compose(env_file, sub)
        assert all("config" in c for c in fake.calls), "nothing but the render may have run"


def test_a_good_effective_config_lets_the_call_through(monkeypatch, env_files):
    fake = patch(monkeypatch, {"a": service("never"), "b": service("never")})
    verify.run_compose(env_files(True), ["up", "-d", "--no-build", "--pull", "never"])
    assert len(fake.calls) == 2
    render, real = fake.calls
    assert render[-3:] == ["config", "--format", "json"] and "*" in render
    assert runstate.LOCAL_IMAGES_FILE in render and real[-1] == "never"


def test_calls_that_start_no_image_skip_the_effective_render(monkeypatch, env_files):
    fake = patch(monkeypatch, {"a": service("always")})
    verify.run_compose(env_files(True), ["exec", "-T", "edge", "nginx", "-t"])
    verify.run_compose(env_files(True), ["stop", "orchestrator"])
    assert len(fake.calls) == 2 and not any("config" in c for c in fake.calls)


def test_a_plain_run_is_not_restricted(monkeypatch, env_files):
    fake = patch(monkeypatch, {})
    verify.run_compose(env_files(False), ["build", "verifier"])
    verify.run_compose(env_files(False), ["up", "-d", "--build"])
    assert len(fake.calls) == 2


def test_an_unsupported_shape_is_refused_before_any_subprocess(monkeypatch, env_files):
    fake = patch(monkeypatch, {"a": service("never")})
    for args in (["restart"], ["up", "-d", "--no-build", "--pull", "never", "--build"], ["create"]):
        with pytest.raises(runstate.SandboxError):
            verify.run_compose(env_files(True), args)
    assert fake.calls == []


# ── one seed per run, enforced where seeding is authorised ──

SEED = ["run", "--rm", "-T", "--no-deps", "verifier", "seed"]


def test_a_second_seed_is_refused_at_the_entry_point(monkeypatch, env_files):
    env_file = env_files(True, pack=True)
    fake = patch(monkeypatch, {"a": service("never")})
    verify.run_compose(env_file, SEED)
    ran = len(fake.calls)
    assert (env_file.parent / "seed-attempted").exists()
    with pytest.raises(runstate.SandboxError, match="already attempted"):
        verify.run_compose(env_file, SEED)
    assert len(fake.calls) == ran, "the refused call must not reach docker at all"


def test_the_seed_is_claimed_before_it_runs_and_stays_claimed_after_a_failure(
    monkeypatch, env_files
):
    env_file = env_files(True, pack=True)
    seen = {}

    def crash(cmd, **kw):
        if "config" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"services": {"a": service()}}), ""
            )
        seen["claimed_at_run_time"] = (env_file.parent / "seed-attempted").exists()
        raise OSError("docker vanished")

    monkeypatch.setattr(verify.subprocess, "run", crash)
    monkeypatch.setattr(runstate, "validate_endpoint", lambda e, p=None: e)
    with pytest.raises(OSError):
        verify.run_compose(env_file, SEED)
    assert seen["claimed_at_run_time"] is True
    with pytest.raises(runstate.SandboxError, match="already attempted"):
        verify.run_compose(env_file, SEED)


def test_only_the_seed_call_claims_it(monkeypatch, env_files):
    env_file = env_files(True, pack=True)
    patch(monkeypatch, {"a": service("never")})
    for call in (
        ["run", "--rm", "-T", "--no-deps", "tlsgen"],
        ["run", "--rm", "-T", "--no-deps", "verifier", "live", "--phases", "main"],
        ["run", "--rm", "-T", "--no-deps", "verifier", "live", "--phases", "error-path"],
        ["exec", "-T", "edge", "nginx", "-t"],
    ):
        verify.run_compose(env_file, call)
    assert not (env_file.parent / "seed-attempted").exists()
    verify.run_compose(env_file, SEED)
    assert (env_file.parent / "seed-attempted").exists()


def test_each_run_has_its_own_seed_marker(monkeypatch, env_files, tmp_path):
    patch(monkeypatch, {"a": service("never")})
    first, second = env_files(True, pack=True), env_files(True, pack=True)
    second2 = second.parent.parent / "other" / "sandbox.env"
    second2.parent.mkdir()
    second2.write_text(second.read_text())
    (second2.parent / "owner.json").write_text(second.parent.joinpath("owner.json").read_text())
    verify.run_compose(first, SEED)
    verify.run_compose(second2, SEED)


def test_a_smoke_run_is_not_marked(monkeypatch, env_files):
    env_file = env_files(False)
    patch(monkeypatch, {})
    verify.run_compose(env_file, SEED)
    verify.run_compose(env_file, SEED)
    assert not (env_file.parent / "seed-attempted").exists()


def test_the_script_no_longer_owns_the_marker():
    text = (HERE / "rehearse.sh").read_text()
    assert "seed-attempted" not in text
    assert "def claim_seed" in (HERE / "verify.py").read_text()
