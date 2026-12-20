"""Local-images-only: no build and no pull for any compose call of a pack run."""

import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import audit
import pytest
import runstate
import verify

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
SCRIPT = HERE / "rehearse.sh"
REHEARSE = SCRIPT.read_text()
MAKEFILE = (ROOT / "Makefile").read_text()


def code_of(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def branch(text: str, which: str) -> str:
    """The text of the `if [ "$LOCAL_IMAGES" = 1 ]` branch ("then") or its `else`."""
    body = code_of(text).split('if [ "$LOCAL_IMAGES" = 1 ]; then\n  UP=', 1)[1]
    then, _, rest = body.partition("\nelse\n")
    return "UP=" + then if which == "then" else rest.split("\nfi\n", 1)[0]


def sbx_calls(local: bool) -> list[list[str]]:
    """Every `sbx ...` call the script makes on one side of the LOCAL_IMAGES branch."""
    code = code_of(REHEARSE)
    start = code.index('if [ "$LOCAL_IMAGES" = 1 ]; then\n  UP=')
    fi = "\nfi\n"
    end = code.index(fi, start) + len(fi)
    block = code[start:end].removesuffix(fi)
    then, _, other = block.partition("\nelse\n")
    kept = then.split("\n", 1)[1] if local else other
    lines = (code[:start] + kept + "\n" + code[end:]).splitlines()
    up_line = next(ln for ln in lines if ln.strip().startswith("UP=("))
    up = shlex.split(re.search(r"UP=\((.*?)\)", up_line).group(1))
    calls = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("sbx ") or stripped.startswith("sbx()"):
            continue
        command = re.split(r"\s*\|{1,2}\s*", stripped)[0]
        tokens = [t for t in shlex.split(command)[1:] if not re.fullmatch(r"\d*>&?\d*", t)]
        calls.append([t for tok in tokens for t in (up if tok == "${UP[@]}" else [tok])])
    return calls


def test_local_images_skips_build_and_pull():
    then = branch(REHEARSE, "then")
    assert "UP=(up -d --no-build --pull never --wait --wait-timeout 600)" in then
    assert "build" not in then.replace("--no-build", "")
    otherwise = branch(REHEARSE, "else")
    assert "sbx build verifier" in otherwise and "UP=(up -d --build --wait" in otherwise
    assert "--pull never" not in otherwise, "the smoke default is unchanged"


def test_the_smoke_default_builds_as_in_sbx02():
    calls = sbx_calls(local=False)
    assert ["build", "verifier"] in calls
    assert ["up", "-d", "--build", "--wait", "--wait-timeout", "600"] in calls
    assert not any("--no-build" in c for c in calls)


def test_every_compose_call_of_a_local_images_run_passes_the_wrapper_check():
    calls = sbx_calls(local=True)
    subs = {runstate.compose_subcommand(c) for c in calls}
    assert {"run", "up", "exec", "stop"} <= subs
    assert "build" not in subs and "pull" not in subs
    for call in calls:
        verify.check_local_images_args(call)
    assert ["up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "600"] in calls
    one_offs = [c for c in calls if c[0] == "run"]
    assert {c[-1] if c[-1] in ("tlsgen", "verifier") else c[-3] for c in one_offs} >= {"tlsgen"}
    assert len(one_offs) >= 4, "tlsgen plus the verifier's seed and both live phases"


@pytest.fixture
def run_env(tmp_path):
    def make(local: bool):
        env = audit.generate_env()
        if local:
            env["SANDBOX_LOCAL_IMAGES"] = "1"
        run_dir = tmp_path / ("local" if local else "plain")
        run_dir.mkdir()
        (run_dir / "sandbox.env").write_text(audit.render_env(env))
        (run_dir / "owner.json").write_text(json.dumps({"endpoint": "unix:///var/run/docker.sock"}))
        return run_dir / "sandbox.env"

    return make


def run_with(monkeypatch, env_file, args):
    seen: list[list[str]] = []

    def fake(cmd, **kw):
        seen.append(list(cmd))
        out = ""
        if "config" in cmd:
            services = {n: {"image": "x:1", "pull_policy": "never"} for n in audit.ALL_SERVICES}
            out = json.dumps({"services": services})
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(verify.subprocess, "run", fake)
    monkeypatch.setattr(runstate, "validate_endpoint", lambda e, p=None: e)
    verify.run_compose(env_file, args)
    return seen


def test_the_wrapper_adds_the_overlay_to_every_call_of_a_local_images_run(monkeypatch, run_env):
    env_file = run_env(True)
    for call in sbx_calls(local=True):
        cmd = run_with(monkeypatch, env_file, call)[-1]
        assert cmd[-len(call) - 2 : -len(call)] == ["-f", runstate.LOCAL_IMAGES_FILE]
        assert cmd[: -len(call)].count("-f") == 3


def test_the_wrapper_refuses_a_build_or_pull_before_running_anything(monkeypatch, run_env):
    env_file = run_env(True)
    for call in (
        ["build", "verifier"],
        ["pull"],
        ["up", "-d"],
        ["up", "--build", "-d"],
        ["run", "--build", "verifier"],
    ):
        called: list = []
        monkeypatch.setattr(verify.subprocess, "run", lambda *a, _log=called, **k: _log.append(a))
        with pytest.raises(runstate.SandboxError):
            verify.run_compose(env_file, call)
        assert called == []


def test_a_plain_run_is_unchanged(monkeypatch, run_env):
    env_file = run_env(False)
    (cmd,) = run_with(monkeypatch, env_file, ["build", "verifier"])
    assert runstate.LOCAL_IMAGES_FILE not in cmd
    assert cmd[-2:] == ["build", "verifier"]


def test_image_check_missing_image_stops():
    cfg = {
        "services": {
            "a": {"image": "alpine:3.22", "pull_policy": "never"},
            "b": {"image": "helix-sandbox/web:rehearsal", "pull_policy": "never"},
        }
    }
    asked: list[str] = []

    def runner(cmd):
        asked.append(cmd[-1])
        if cmd[-1].startswith("helix-sandbox"):
            return subprocess.CompletedProcess(cmd, 1, "", "No such image")
        return subprocess.CompletedProcess(cmd, 0, "sha256:abc\n", "")

    errors, ids = verify.image_check_errors(cfg, runner)
    assert any("helix-sandbox/web:rehearsal is not present locally" in e for e in errors)
    assert ids == {"alpine:3.22": "sha256:abc"}
    assert all(c in ("alpine:3.22", "helix-sandbox/web:rehearsal") for c in asked)


def test_image_check_records_every_image_id_and_each_image_once():
    cfg = {
        "services": {
            "ns": {"image": "alpine:3.22", "pull_policy": "never"},
            "other": {"image": "alpine:3.22", "pull_policy": "never"},
        }
    }
    calls: list[list[str]] = []

    def runner(cmd):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "sha256:1\n", "")

    errors, ids = verify.image_check_errors(cfg, runner)
    assert errors == [] and ids == {"alpine:3.22": "sha256:1"} and len(calls) == 1
    assert calls[0][:3] == ["docker", "image", "inspect"]


def test_image_check_refuses_a_config_that_could_still_pull_or_build():
    cfg = {
        "services": {
            "a": {"image": "x:1"},
            "b": {"image": "y:1", "pull_policy": "never", "build": {"context": "."}},
        }
    }
    errors, _ = verify.image_check_errors(
        cfg, lambda c: subprocess.CompletedProcess(c, 0, "sha256:1", "")
    )
    assert any("a: pull_policy must be never" in e for e in errors)
    assert any("b: still has a build section" in e for e in errors)


def test_image_check_with_an_empty_daemon_answer_is_a_failure():
    cfg = {"services": {"a": {"image": "x:1", "pull_policy": "never"}}}
    errors, ids = verify.image_check_errors(
        cfg, lambda c: subprocess.CompletedProcess(c, 0, "  \n", "")
    )
    assert errors and ids == {}


def test_static_audit_accepts_flag():
    assert audit.audit_scripts({"rehearse.sh": REHEARSE, "Makefile": MAKEFILE}) == []


@pytest.mark.parametrize(
    ("old", "new", "needle"),
    [
        ("--no-build --pull never", "--no-build", "build and pull belong"),
        ("--no-build --pull never", "--pull never", "build and pull belong"),
        ('"${VERIFY[@]}" image-check --env-file "$ENV_FILE" | tee "$LOG"', "true", "image-check"),
        (
            '"${VERIFY[@]}" fresh-target --env-file "$ENV_FILE" | tee -a "$LOG"',
            "true",
            "fresh-target",
        ),
        (
            '"${VERIFY[@]}" fresh-volumes --env-file "$ENV_FILE" | tee -a "$LOG"',
            "true",
            "fresh-volumes",
        ),
        ("  LOCAL_IMAGES=1\nfi", "  :\nfi", "imply --local-images"),
        ("verifier seed | tee", "verifier seed || true | tee", "failed seed"),
    ],
)
def test_the_audit_refuses_a_rehearse_script_that_lost_a_guard(old, new, needle):
    assert old in REHEARSE, old
    errors = audit.audit_scripts({"rehearse.sh": REHEARSE.replace(old, new), "Makefile": MAKEFILE})
    assert any(needle in e for e in errors), errors


def test_the_audit_refuses_a_build_in_front_of_the_local_branch():
    early = REHEARSE.replace(
        "sbx run --rm -T --no-deps tlsgen",
        "sbx build verifier\nsbx run --rm -T --no-deps tlsgen",
        1,
    )
    errors = audit.audit_scripts({"rehearse.sh": early, "Makefile": MAKEFILE})
    assert any("precedes" in e for e in errors)


def test_image_and_target_gates_run_before_the_first_compose_call():
    code = code_of(REHEARSE)
    first = code.index("sbx run")
    assert code.index("image-check") < first and code.index("fresh-target") < first
    assert code.index("fresh-volumes") > code.index('sbx "${UP[@]}"')
    assert code.index("fresh-volumes") < code.index("verifier seed")


def test_a_pack_needs_its_commit_before_anything_runs():
    bash = shutil.which("bash")
    if not bash or subprocess.run([bash, "-c", 'test -r "$0"', SCRIPT.as_posix()]).returncode:
        pytest.skip("needs a bash that can read the script")
    for args in (["--pack", "demo-v1"], ["--pack-commit", "a" * 40]):
        proc = subprocess.run(
            [bash, SCRIPT.as_posix(), *args], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 2 and "go together" in proc.stderr


def test_make_sandbox_rehearse_passes_the_pack_pin_through():
    assert "--pack $(PACK) --pack-commit $(PACK_COMMIT)" in MAKEFILE
    assert "$(if $(LOCAL_IMAGES),--local-images)" in MAKEFILE
    recipe = audit.sandbox_make_recipes(MAKEFILE)
    assert "netless.sh packgen.py replay" in recipe
    assert "docker compose" not in recipe
