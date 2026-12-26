"""SBX-04 synthetic canary: the verifier's contract, its pinning to the worker, and the wiring."""

import hashlib
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import audit
import ignore
import pytest
import verify
from test_pack_trust import needs_docker, render

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
WORKER_CANARY = ROOT / "worker" / "helix" / "worker" / "canary.py"
REHEARSE = (HERE / "rehearse.sh").read_text()


def worker_constant(name: str) -> str:
    m = re.search(rf'^{name} = "([^"]*)"$', WORKER_CANARY.read_text(), re.M)
    assert m, name
    return m.group(1)


def test_verifier_constants_equal_the_worker_module() -> None:
    assert verify.CANARY_WORKFLOW == worker_constant("WORKFLOW")
    assert verify.CANARY_SUBMITTED_BY == worker_constant("SUBMITTED_BY")
    assert "synthetic" in verify.CANARY_SUBMITTED_BY
    assert "not a live workflow" in verify.CANARY_SUBMITTED_BY


def good(probe: str) -> dict:
    return {
        "synthetic": True,
        "kind": "sandbox_canary",
        "probe": probe,
        "probe_sha256": hashlib.sha256(probe.encode()).hexdigest(),
        "model_calls": 0,
        "cost_usd": 0,
        "note": "synthetic canary: no model, corpus or retrieval was used",
    }


def test_probe_is_a_safe_timestamp() -> None:
    probe = verify.canary_probe(datetime(2026, 12, 24, 22, 0, 5, tzinfo=UTC))
    assert probe == "canary-20261224T220005Z"
    assert re.fullmatch(r"^[A-Za-z0-9:._-]{1,64}$", probe)


def test_the_synthetic_contract_passes() -> None:
    assert verify.canary_result_errors(good("p"), "p") == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(synthetic=False),
        lambda d: d.update(model_calls=1),
        lambda d: d.update(cost_usd=0.01),
        lambda d: d.update(kind="deep_research"),
        lambda d: d.update(probe="other"),
        lambda d: d.update(probe_sha256="0" * 64),
        lambda d: d.update(answer="a live answer"),
        lambda d: d.pop("synthetic"),
    ],
)
def test_any_departure_from_the_contract_fails(mutate) -> None:
    out = good("p")
    mutate(out)
    assert verify.canary_result_errors(out, "p")


def test_a_non_object_output_fails() -> None:
    assert verify.canary_result_errors({"result": "x"}["result"], "p")
    assert verify.canary_result_errors(None, "p")


def test_canary_is_a_phase_of_its_own_never_part_of_main() -> None:
    assert "canary" not in dict(verify.MAIN_PHASES)
    ap = verify.build_parser()
    assert ap.parse_args(["live", "--phases", "canary"]).phases == "canary"


def test_canary_service_is_profile_gated_and_counted() -> None:
    assert "canary" in audit.ALL_SERVICES
    assert "canary" not in audit.EXPECTED_SERVICES
    assert "canary" not in audit.IMAGE_CHECK_SERVICES
    assert "canary" in audit.SHARED_NS_SERVICES


@pytest.mark.parametrize(
    ("path", "included"),
    [
        ("worker/helix/worker/canary.py", True),
        ("worker/helix/runtime/remote_engine.py", True),
        ("worker/helix/v1/orchestrator_pb2.py", True),
        ("worker/helix/workflows/deep_research.py", False),
        ("worker/helix/tools/litellm_adapter.py", False),
        ("worker/helix/worker/__main__.py", False),
        ("worker/pyproject.toml", False),
        ("worker/helix/.env", False),
    ],
)
def test_build_context_admits_only_the_canary_files(path: str, included: bool) -> None:
    rules = ignore.parse_rules((HERE / "Dockerfile.dockerignore").read_text())
    assert ignore.included(path, rules) is included


def test_every_file_the_canary_image_copies_is_in_the_context() -> None:
    docker = (HERE / "Dockerfile").read_text()
    stage = docker[docker.index("AS canary") :]
    copied = [t for ln in re.findall(r"^COPY (.+?) \./", stage, re.M | re.S) for t in ln.split()]
    copied = [t for t in copied if t.startswith("worker/")]
    rules = ignore.parse_rules((HERE / "Dockerfile.dockerignore").read_text())
    assert len(copied) == 16
    for path in copied:
        assert (ROOT / path).is_file(), path
        assert ignore.included(path, rules), path


def test_a_change_to_any_file_in_the_canary_image_runs_the_rehearsal() -> None:
    docker = (HERE / "Dockerfile").read_text()
    stage = docker[docker.index("AS canary") :]
    copied = {
        t
        for ln in re.findall(r"^COPY (.+?) \./", stage, re.M | re.S)
        for t in ln.split()
        if t.startswith("worker/")
    }
    workflow = (ROOT / ".github" / "workflows" / "sandbox-rehearsal.yml").read_text()
    paths = workflow[workflow.index("    paths:") : workflow.index("workflow_dispatch:")]
    assert {p for p in re.findall(r'^      - "(worker/[^"]+)"$', paths, re.M)} == copied


def unit_calls() -> list[tuple[str, list[str]]]:
    """The hourly unit's Exec lines, as (key, compose arguments)."""
    unit = (ROOT / "infra" / "oci" / "systemd" / "helix-canary@.service").read_text()
    lines = re.findall(r"^(Exec\w+)=(.+)$", unit, re.M)
    assert all("verify.py compose --env-file ${HELIX_SANDBOX_ENV} -- " in c for _, c in lines)
    return [(k, c.split(" -- ", 1)[1].split()) for k, c in lines]


def test_the_hourly_unit_starts_the_worker_checks_and_stops_it() -> None:
    calls = unit_calls()
    assert [k for k, _ in calls] == ["ExecStartPre", "ExecStart", "ExecStopPost"]
    start, check, stop = (args for _, args in calls)
    # Every line is a shape a local-images run accepts.
    for args in (start, check, stop):
        verify.check_local_images_args(args)
    assert start[:3] == ["--profile", "canary", "up"] and start[-1] == "canary"
    # A check never starts or restarts another service: that would hide an outage.
    assert "--no-deps" in start and "--no-deps" in check
    assert check[-3:] == ["live", "--phases", "canary"]
    assert stop == ["stop", "canary"]


def test_a_local_images_up_may_name_only_the_canary() -> None:
    up = ["up", "-d", "--no-deps", "--no-build", "--pull", "never"]
    verify.check_local_images_args([*up, "canary"])
    for other in ("postgres", "orchestrator", "verifier"):
        with pytest.raises(verify.SandboxError):
            verify.check_local_images_args([*up, "canary", other])


@pytest.mark.parametrize("profile", ["canary", "*"])
def test_a_pack_run_never_starts_the_canary_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    env = tmp_path / "sandbox.env"
    env.write_text("SANDBOX_PACK_MODE=pack\nSANDBOX_LOCAL_IMAGES=1\n")
    monkeypatch.setattr(verify.runstate, "pinned_endpoint", lambda _: "unix:///x")
    monkeypatch.setattr(verify.runstate, "pinned_env", lambda *_: {})
    monkeypatch.setattr(verify, "project_of", lambda *_: "p")
    monkeypatch.setattr(verify.subprocess, "run", lambda *a, **k: pytest.fail("compose ran"))
    args = ["--profile", profile, *unit_calls()[0][1][2:]]
    with pytest.raises(verify.SandboxError, match="pack run never starts the canary"):
        verify.run_compose(env, args, validate=False)


def test_rehearse_refuses_canary_with_a_pack_and_stops_it_before_the_error_path() -> None:
    assert 'if [ "$CANARY" = 1 ] && [ -n "$PACK" ]; then' in REHEARSE
    canary_at = REHEARSE.index("verifier live --phases canary")
    assert REHEARSE.index("verifier live --phases main") < canary_at
    assert canary_at < REHEARSE.index("sbx stop canary") < REHEARSE.index("sbx stop orchestrator")


@needs_docker
def test_canary_renders_in_the_namespace_hardened_and_local_only() -> None:
    cfg, _ = render({"SANDBOX_LOCAL_IMAGES": "1"}, local=True)
    svc = cfg["services"]["canary"]
    assert svc["profiles"] == ["canary"]
    assert svc["network_mode"] == "service:ns"
    assert not svc.get("ports")
    assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert svc["pull_policy"] == "never" and "build" not in svc
    assert svc["environment"]["ORCHESTRATOR_GRPC"] == "grpc://127.0.0.1:50051"
    assert svc["labels"][audit.RUN_LABEL]


def test_canary_worker_module_compiles_standalone() -> None:
    subprocess.run([sys.executable, "-m", "py_compile", str(WORKER_CANARY)], check=True)
