"""Local-images runs accept only the supported compose command shapes; one seed per run."""

import json
import re
import subprocess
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


def full(policy: str | None = "never", **overrides: dict) -> dict:
    """The complete service map of the run (every profile), all with the same policy."""
    services = {name: service(policy) for name in sorted(audit.ALL_SERVICES)}
    services.update(overrides)
    return services


@pytest.fixture
def env_files(tmp_path, monkeypatch):
    """Env files laid out exactly as `run-acquire` does: <local>/runs/<run id>/ beside a lock."""
    local = tmp_path / "local"
    monkeypatch.setattr(verify, "local_dir", lambda: local)

    def make(local_images: bool, pack: bool = False, hold_lock: bool = True):
        env = audit.generate_env()
        rid = env["SANDBOX_RUN_ID"]
        if local_images:
            env["SANDBOX_LOCAL_IMAGES"] = "1"
        if pack:
            env.update(
                {
                    "SANDBOX_PACK_MODE": "pack",
                    "SANDBOX_PACK_DIR": f"./infra/sandbox/.local/runs/{rid}/pack",
                    "SANDBOX_PACK_DIGEST": "a" * 64,
                    "SANDBOX_PACK_COMMIT": "b" * 40,
                }
            )
        run_dir = local / "runs" / rid
        run_dir.mkdir(parents=True)
        identity = {"owner_pid": 4242, "owner_start": "2026-12-19T23:00:00Z", "created": ACQUIRED}
        owner = {
            "run_id": rid,
            "token": "t" * 32,
            "endpoint": "unix:///var/run/docker.sock",
            "state": "active",
            **identity,
        }
        (run_dir / "sandbox.env").write_text(audit.render_env(env))
        (run_dir / "owner.json").write_text(json.dumps(owner))
        if hold_lock:
            (local / "rehearsal.lock").write_text(json.dumps({"run_id": rid, **identity}))
        return run_dir / "sandbox.env"

    return make


ACQUIRED = "2026-12-19T23:00:00+00:00"


class Daemonless:
    """Stands in for subprocess.run: answers `config` with a chosen render result."""

    def __init__(self, services: dict | None, returncode: int = 0, raw: str | None = None) -> None:
        self.services, self.returncode, self.raw, self.calls = services, returncode, raw, []

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if "config" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        out = self.raw if self.raw is not None else json.dumps({"services": self.services})
        return subprocess.CompletedProcess(
            cmd, self.returncode, out, "boom" if self.returncode else ""
        )


def patch(monkeypatch, services: dict | None = None, **kw) -> Daemonless:
    fake = Daemonless(full() if services is None else services, **kw)
    monkeypatch.setattr(verify.subprocess, "run", fake)
    monkeypatch.setattr(runstate, "validate_endpoint", lambda e, p=None: e)
    return fake


UP = ["up", "-d", "--no-build", "--pull", "never"]
RUN = ["run", "--rm", "verifier", "seed"]


@pytest.mark.parametrize("sub", [UP, RUN], ids=["up", "run"])
def test_run_and_up_check_the_effective_policy_before_starting_anything(
    monkeypatch, env_files, sub
):
    env_file = env_files(True)
    for bad in (
        full(web=service("always")),
        full(web=service(None)),
        full(web=service("missing")),
        full(web=service("never", build=True)),
        full(web=service("build")),
    ):
        fake = patch(monkeypatch, bad)
        with pytest.raises(runstate.SandboxError, match="effective"):
            verify.run_compose(env_file, sub)
        assert all("config" in c for c in fake.calls), "nothing but the render may have run"


@pytest.mark.parametrize("sub", [UP, RUN], ids=["up", "run"])
@pytest.mark.parametrize("returncode", [1, 2, 125])
def test_a_failed_render_never_authorises_a_start_even_with_parseable_stdout(
    monkeypatch, env_files, sub, returncode
):
    """Exit non-zero with a perfectly good-looking config on stdout still refuses."""
    fake = patch(monkeypatch, full(), returncode=returncode)
    with pytest.raises(runstate.SandboxError, match="render"):
        verify.run_compose(env_files(True), sub)
    assert all("config" in c for c in fake.calls)


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        '{"services": {}}',
        '{"services": null}',
        '{"services": []}',
        '{"services": "x"}',
        "[]",
        "null",
        "",
        "not json",
        '{"services": {"web": "x"}}',
    ],
)
@pytest.mark.parametrize("sub", [UP, RUN], ids=["up", "run"])
def test_a_successful_render_without_a_service_map_never_authorises_a_start(
    monkeypatch, env_files, sub, raw
):
    fake = patch(monkeypatch, raw=raw)
    with pytest.raises(runstate.SandboxError, match="effective"):
        verify.run_compose(env_files(True), sub)
    assert all("config" in c for c in fake.calls)


def test_an_incomplete_or_surprising_service_map_never_authorises_a_start(monkeypatch, env_files):
    env_file = env_files(True)
    for name in sorted(audit.ALL_SERVICES):
        partial = {k: v for k, v in full().items() if k != name}
        patch(monkeypatch, partial)
        with pytest.raises(runstate.SandboxError, match=f"missing.*{name}"):
            verify.run_compose(env_file, UP)
    patch(monkeypatch, full(intruder=service("never")))
    with pytest.raises(runstate.SandboxError, match="intruder"):
        verify.run_compose(env_file, UP)


def test_audit_local_images_demands_a_service_map_and_the_expected_services():
    assert audit.audit_local_images({}) and audit.audit_local_images({"services": {}})
    assert audit.audit_local_images({"services": []}) and audit.audit_local_images({"services": 3})
    assert audit.audit_local_images({"services": {"a": 1}})
    one = {"services": {"a": service()}}
    assert audit.audit_local_images(one) == []
    assert audit.audit_local_images(one, {"a"}) == []
    assert any("missing" in e for e in audit.audit_local_images(one, {"a", "b"}))
    assert any("unexpected" in e for e in audit.audit_local_images(one, {"b"}))
    assert audit.audit_local_images({"services": full()}, audit.ALL_SERVICES) == []


def test_the_expected_service_map_is_every_service_of_both_compose_files():
    names: set[str] = set()
    for path in (HERE.parent / "compose" / "docker-compose.yml", HERE / "compose.sandbox.yml"):
        text = path.read_text()
        block = text.split("\nservices:\n", 1)[1]
        names |= set(re.findall(r"^  ([a-z-]+):\s*$", block, re.MULTILINE))
    assert names == set(audit.ALL_SERVICES)


def test_the_rehearsal_checks_every_pulled_compose_image():
    root = HERE.parent.parent
    workflow = (root / ".github" / "workflows" / "sandbox-rehearsal.yml").read_text()
    listed = set(re.findall(r'[^\s"=]+', workflow))
    for path in (HERE.parent / "compose" / "docker-compose.yml", HERE / "compose.sandbox.yml"):
        for image in re.findall(r"^\s+image:\s*(\S+)", path.read_text(), re.MULTILINE):
            if not image.startswith("helix-sandbox/"):  # built by the rehearsal, never pulled
                assert image in listed, image


def test_a_good_effective_config_lets_the_call_through(monkeypatch, env_files):
    fake = patch(monkeypatch)
    verify.run_compose(env_files(True), UP)
    assert len(fake.calls) == 2
    render, real = fake.calls
    assert render[-3:] == ["config", "--format", "json"] and "*" in render
    assert runstate.LOCAL_IMAGES_FILE in render and real[-1] == "never"


def test_calls_that_start_no_image_skip_the_effective_render(monkeypatch, env_files):
    fake = patch(monkeypatch, full(web=service("always")))
    verify.run_compose(env_files(True), ["exec", "-T", "edge", "nginx", "-t"])
    verify.run_compose(env_files(True), ["stop", "orchestrator"])
    assert len(fake.calls) == 2 and not any("config" in c for c in fake.calls)


def test_a_plain_run_is_not_restricted(monkeypatch, env_files):
    fake = patch(monkeypatch, {})
    verify.run_compose(env_files(False), ["build", "verifier"])
    verify.run_compose(env_files(False), ["up", "-d", "--build"])
    assert len(fake.calls) == 2


def test_an_unsupported_shape_is_refused_before_any_subprocess(monkeypatch, env_files):
    fake = patch(monkeypatch)
    for args in (["restart"], [*UP, "--build"], ["create"]):
        with pytest.raises(runstate.SandboxError):
            verify.run_compose(env_files(True), args)
    assert fake.calls == []


# ── one seed per acquired run, enforced where seeding is authorised ──

SEED = ["run", "--rm", "-T", "--no-deps", "verifier", "seed"]


def test_a_second_seed_is_refused_at_the_entry_point(monkeypatch, env_files):
    env_file = env_files(True, pack=True)
    fake = patch(monkeypatch)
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
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"services": full()}), "")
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
    patch(monkeypatch)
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


def test_each_acquired_run_has_its_own_seed_marker(monkeypatch, env_files):
    patch(monkeypatch)
    first = env_files(True, pack=True)
    verify.run_compose(first, SEED)
    second = env_files(True, pack=True)  # a later run now holds the lock
    verify.run_compose(second, SEED)
    assert (first.parent / "seed-attempted").exists() and (
        second.parent / "seed-attempted"
    ).exists()


def test_a_smoke_run_is_not_marked(monkeypatch, env_files):
    env_file = env_files(False)
    patch(monkeypatch)
    verify.run_compose(env_file, SEED)
    verify.run_compose(env_file, SEED)
    assert not (env_file.parent / "seed-attempted").exists()


def test_the_script_no_longer_owns_the_marker():
    text = (HERE / "rehearse.sh").read_text()
    assert "seed-attempted" not in text
    assert "def claim_seed" in (HERE / "verify.py").read_text()


# ── the env file must be the acquired run's own ──


def copied_elsewhere(env_file: Path, where: Path) -> Path:
    where.mkdir(parents=True)
    for name in ("sandbox.env", "owner.json"):
        (where / name).write_text((env_file.parent / name).read_text())
    return where / "sandbox.env"


def refused_without_a_marker(monkeypatch, env_file: Path, *dirs: Path) -> None:
    fake = patch(monkeypatch)
    with pytest.raises(runstate.SandboxError, match="acquired run|lock|owner"):
        verify.run_compose(env_file, SEED)
    assert fake.calls == [], "no process may start for an unbound env file"
    for d in (env_file.parent, *dirs):
        assert not (d / "seed-attempted").exists()


def test_a_copy_of_the_env_and_owner_outside_the_runs_directory_cannot_claim(
    monkeypatch, env_files, tmp_path
):
    real = env_files(True, pack=True)
    elsewhere = copied_elsewhere(real, tmp_path / "somewhere" / "else")
    refused_without_a_marker(monkeypatch, elsewhere, real.parent)


def test_a_copy_under_another_runs_name_cannot_claim(monkeypatch, env_files):
    real = env_files(True, pack=True)
    other = real.parent.parent / "ffffffffffff"
    elsewhere = copied_elsewhere(real, other)
    refused_without_a_marker(monkeypatch, elsewhere, real.parent)


def test_the_run_id_in_the_env_must_match_its_directory_and_the_lock(monkeypatch, env_files):
    real = env_files(True, pack=True)
    local = real.parent.parent.parent
    lock = json.loads((local / "rehearsal.lock").read_text())
    (local / "rehearsal.lock").write_text(json.dumps({**lock, "run_id": "ffffffffffff"}))
    refused_without_a_marker(monkeypatch, real)


def test_no_lock_means_no_seed(monkeypatch, env_files):
    real = env_files(True, pack=True, hold_lock=False)
    refused_without_a_marker(monkeypatch, real)


def test_a_malformed_lock_means_no_seed(monkeypatch, env_files):
    real = env_files(True, pack=True)
    (real.parent.parent.parent / "rehearsal.lock").write_text("not json")
    refused_without_a_marker(monkeypatch, real)


@pytest.mark.parametrize(
    "edit",
    [
        {"run_id": "ffffffffffff"},
        {"state": "cleanup-failed"},
        {"state": "released"},
        {"owner_pid": 1},
        {"owner_start": "other"},
    ],
    ids=lambda e: next(iter(e)) + "=" + str(next(iter(e.values()))),
)
def test_the_ownership_record_must_name_this_run_active_and_the_lock_owner(
    monkeypatch, env_files, edit
):
    real = env_files(True, pack=True)
    owner = json.loads((real.parent / "owner.json").read_text())
    (real.parent / "owner.json").write_text(json.dumps({**owner, **edit}))
    refused_without_a_marker(monkeypatch, real)


def test_a_missing_ownership_record_means_no_seed(monkeypatch, env_files):
    real = env_files(True, pack=True)
    (real.parent / "owner.json").unlink()
    refused_without_a_marker(monkeypatch, real)


def test_a_symlinked_run_directory_cannot_claim(monkeypatch, env_files, tmp_path):
    real = env_files(True, pack=True)
    link = tmp_path / "link-to-run"
    try:
        link.symlink_to(real.parent, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privilege here")
    refused_without_a_marker(monkeypatch, link / "sandbox.env", real.parent)


def test_a_dotdot_path_to_the_canonical_file_resolves_and_claims_there(monkeypatch, env_files):
    real = env_files(True, pack=True)
    spelled = real.parent / ".." / real.parent.name / "sandbox.env"
    patch(monkeypatch)
    verify.run_compose(spelled, SEED)
    assert (real.parent / "seed-attempted").exists()


def test_a_second_claim_through_a_different_spelling_is_still_refused(monkeypatch, env_files):
    real = env_files(True, pack=True)
    patch(monkeypatch)
    verify.run_compose(real, SEED)
    spelled = real.parent / ".." / real.parent.name / "sandbox.env"
    with pytest.raises(runstate.SandboxError, match="already attempted"):
        verify.run_compose(spelled, SEED)


def test_the_binding_returns_the_canonical_run_directory(env_files):
    real = env_files(True, pack=True)
    assert runstate.bind_run_dir(real.parent.parent.parent, real) == real.parent.resolve()


def test_image_check_needs_the_complete_service_map_and_a_clean_render():
    complete = {"services": {n: service() for n in sorted(audit.IMAGE_CHECK_SERVICES)}}

    def runner(cmd):
        return subprocess.CompletedProcess(cmd, 0, "sha256:1\n", "")

    errors, ids = verify.image_check_errors(complete, runner, audit.IMAGE_CHECK_SERVICES)
    assert errors == [] and ids == {"x:1": "sha256:1"}
    short = {"services": {k: v for k, v in complete["services"].items() if k != "edge"}}
    errors, _ = verify.image_check_errors(short, runner, audit.IMAGE_CHECK_SERVICES)
    assert any("missing services: edge" in e for e in errors)
    for empty in ({}, {"services": {}}, {"services": None}):
        errors, ids = verify.image_check_errors(empty, runner, audit.IMAGE_CHECK_SERVICES)
        assert errors and ids == {}
