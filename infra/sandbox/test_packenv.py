"""Isolation witnesses, forbidden environment and the network-denied runner script."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import packenv
import pytest

HERE = Path(__file__).parent
SCRIPT = HERE / "netless.sh"
BASH = shutil.which("bash")
DEV_HEADER = "Inter-|   Receive\n face |bytes\n"


def proc(
    tmp_path: Path, *, dev: str | None = None, route: str | None = None, route6: str | None = None
):
    root = tmp_path / "net"
    root.mkdir()
    if dev is not None:
        (root / "dev").write_text(DEV_HEADER + dev)
    if route is not None:
        (root / "route").write_text("Iface\tDestination\tGateway\n" + route)
    if route6 is not None:
        (root / "ipv6_route").write_text(route6)
    return root


LO = "    lo: 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
ETH = "  eth0: 1 1 0 0 0 0 0 0 1 1 0 0 0 0 0 0\n"


def test_a_namespace_with_only_loopback_is_network_denied(tmp_path):
    assert packenv.netless_problems(proc(tmp_path, dev=LO, route="", route6="")) == []


def test_an_extra_interface_is_a_problem(tmp_path):
    problems = packenv.netless_problems(proc(tmp_path, dev=LO + ETH))
    assert problems == ["interface eth0 is present"]


def test_a_routed_namespace_is_a_problem(tmp_path):
    root = proc(
        tmp_path, dev=LO, route="eth0\t00000000\t0100000A\n", route6="0" * 32 + " 00 eth0\n"
    )
    problems = packenv.netless_problems(root)
    assert any("ipv4 route via eth0" in p for p in problems)
    assert any("ipv6 route via eth0" in p for p in problems)


def test_loopback_routes_are_fine(tmp_path):
    root = proc(tmp_path, dev=LO, route="lo\t0000007F\t00000000\n", route6="x 00 lo\n")
    assert packenv.netless_problems(root) == []


def test_a_host_without_proc_net_is_not_network_denied(tmp_path):
    problems = packenv.netless_problems(tmp_path / "nope")
    assert problems and "not a Linux network namespace" in problems[0]


@pytest.mark.parametrize(
    "name",
    [
        "HELIX_ENV",
        "HELIX_LLM_CACHE",
        "HELIX_HOLDOUT_UNLOCK",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "REDIS_URL",
        "S3_ENDPOINT",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "ANY_API_KEY",
    ],
)
def test_refuses_env(name):
    problems = packenv.env_problems({name: "x", "PATH": "/usr/bin"})
    assert problems == [f"{name} is set"]


def test_a_clean_environment_is_accepted():
    assert packenv.env_problems({"PATH": "/usr/bin", "HOME": "/tmp", "PYTHONPATH": "worker"}) == []


# ── netless.sh: no fallback ──

needs_bash = pytest.mark.skipif(not BASH, reason="needs bash")


def run_script(tmp_path: Path, fake_bin: dict[str, str], *args: str, python: str | None = None):
    """Run netless.sh with a PATH that holds only the fakes and `dirname`: nothing else on the
    host (a real `unshare`, say) can leak into the decision under test."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    real = shutil.which("dirname")
    assert real, "dirname is needed by the script"
    fake_bin = {"dirname": f'exec "{Path(real).as_posix()}" "$@"\n', **fake_bin}
    for name, body in fake_bin.items():
        f = bindir / name
        f.write_text("#!/bin/sh\n" + body)
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": bindir.as_posix(), "HOME": str(tmp_path)}
    if python is not None:
        env["HELIX_PACKGEN_PYTHON"] = python
    return subprocess.run(
        [BASH or "bash", SCRIPT.as_posix(), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


@needs_bash
def test_netless_refuses_off_linux(tmp_path):
    r = run_script(tmp_path, {"uname": "echo Darwin\n"}, "packgen.py", "netcheck")
    assert r.returncode == 3 and "no fallback" in r.stderr


@needs_bash
def test_netless_refuses_without_unshare(tmp_path):
    r = run_script(tmp_path, {"uname": "echo Linux\n"}, "packgen.py", "netcheck")
    assert r.returncode == 3 and "unshare" in r.stderr


@needs_bash
def test_netless_refuses_without_a_worker_environment(tmp_path):
    fake = {"uname": "echo Linux\n", "unshare": "echo SHOULD-NOT-RUN\n"}
    r = run_script(tmp_path, fake, "packgen.py", "netcheck", python=str(tmp_path / "no-python"))
    assert r.returncode == 3 and "worker Python environment" in r.stderr
    assert "SHOULD-NOT-RUN" not in r.stdout


@needs_bash
def test_netless_needs_a_command(tmp_path):
    python = tmp_path / "py"
    python.write_text("#!/bin/sh\n")
    python.chmod(0o755)
    fake = {"uname": "echo Linux\n", "unshare": "echo SHOULD-NOT-RUN\n"}
    r = run_script(tmp_path, fake, python=str(python))
    assert r.returncode == 2 and "usage" in r.stderr


def test_the_script_unshares_the_network_and_clears_the_environment():
    text = SCRIPT.read_text()
    assert "unshare --net --map-root-user" in text
    assert "env -i" in text
    assert "1.1.1.1" not in text, (
        "isolation is verified from local files, never by sending a packet"
    )
    assert "exec unshare" in text
