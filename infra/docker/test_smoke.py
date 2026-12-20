"""Shell tests for scripts/image_smoke.sh against a fake docker and curl (no daemon, no network)."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.parent
SCRIPT = ROOT / "scripts" / "image_smoke.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash not installed")

FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_LOG"
sub="$1 $2"
case "$sub" in
  "image inspect")
    fmt=""; img=""
    while [ $# -gt 0 ]; do
      case "$1" in --format) fmt="$2"; shift ;; image|inspect) ;; *) img="$1" ;; esac
      shift
    done
    case "$fmt" in
      *Config.User*) echo "${FAKE_USER-10001:10001}" ;;
      *Config.Entrypoint*)
        case "$img" in
          *orchestrator*) echo '["/app/orchestrator"]' ;;
          *collector*) echo '["/app/collector"]' ;;
          *) echo '["node","node_modules/next/dist/bin/next","start","-H","0.0.0.0","-p","3000"]' ;;
        esac ;;
    esac
    exit 0 ;;
  "port "*) echo "${FAKE_PORT_ADDR:-127.0.0.1:49153}"; exit 0 ;;
  "exec "*) echo "${FAKE_EXEC_UID:-10001}"; exit 0 ;;
  "rm "*|"stop "*|"logs "*|"kill "*) exit 0 ;;
esac
if [ "$1" = run ]; then
  args="$*"
  case "$args" in
    *"--entrypoint ls"*|*"--entrypoint /bin/ls"*)
      echo "202606150001_initial_schema.up.sql"; echo "clickhouse"; exit 0 ;;
    *"--entrypoint id"*|*"--entrypoint /bin/busybox"*) echo "${FAKE_RUN_UID:-10001}"; exit 0 ;;
    *" -d "*) echo "fakecid"; exit 0 ;;
  esac
  case "$args" in
    *collector*)
      echo '{"level":"ERROR","msg":"clickhouse connect failed"}'
      exit "${FAKE_GO_EXIT:-1}" ;;
    *HELIX_API_TOKEN*)
      echo '{"level":"ERROR","msg":"migrations failed"}'
      exit "${FAKE_GO_EXIT:-1}" ;;
    *)
      echo '{"level":"ERROR","msg":"config error"}'
      exit "${FAKE_GO_EXIT:-1}" ;;
  esac
fi
exit 0
"""

FAKE_CURL = r"""#!/usr/bin/env bash
out=""; host=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -H) case "$2" in [Hh]ost:*) host="${2#*: }" ;; esac; shift ;;
  esac
  shift
done
echo "curl host=$host" >> "$FAKE_LOG"
case "$host" in
  localhost*|127.0.0.1*) code="${FAKE_GOOD_CODE:-307}"; body="" ;;
  *) code="${FAKE_EVIL_CODE:-403}"; body='{"error":"forbidden: untrusted host"}' ;;
esac
[ -n "$out" ] && printf '%s' "$body" > "$out"
printf '%s' "$code"
"""


def run_smoke(tmp_path: Path, **fake_env: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL)):
        (bindir / name).write_text(body, newline="\n")
        (bindir / name).chmod(0o755)
    log = tmp_path / "calls.log"
    log.write_text("")
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": log.as_posix(),
        "WEB_READY_TIMEOUT": "5",
        "SMOKE_TIMEOUT": "20",
        **fake_env,
    }
    proc = subprocess.run(
        [BASH, SCRIPT.as_posix()], env=env, capture_output=True, text=True, timeout=120
    )
    return proc, log.read_text().splitlines()


def test_script_parses_and_is_executable_by_bash():
    assert subprocess.run([BASH, "-n", SCRIPT.as_posix()]).returncode == 0
    first = SCRIPT.read_text().splitlines()[0]
    assert first == "#!/usr/bin/env bash"
    assert "set -euo pipefail" in SCRIPT.read_text()


def test_happy_path_passes_and_exercises_every_image(tmp_path):
    proc, calls = run_smoke(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    joined = "\n".join(calls)
    for image in ("helix-orchestrator:local", "helix-collector:local", "helix-web:local"):
        assert image in joined
    assert "host=evil.example" in joined


def test_never_builds_pushes_or_logs_in(tmp_path):
    _, calls = run_smoke(tmp_path)
    assert not [c for c in calls if re.match(r"docker (build|buildx|push|login|pull|tag)\b", c)]


def test_go_containers_run_with_no_network_read_only_and_dropped_caps(tmp_path):
    _, calls = run_smoke(tmp_path)
    go_runs = [
        c for c in calls if c.startswith("docker run") and re.search(r"helix-(orch|coll)", c)
    ]
    fail_fast = [c for c in go_runs if "--entrypoint" not in c]
    assert (
        len(fail_fast) >= 3
    )  # orchestrator without token, orchestrator without services, collector
    for c in fail_fast:
        assert "--network none" in c
        assert "--read-only" in c
        assert "--cap-drop ALL" in c
        assert "no-new-privileges" in c
        assert "--user" not in c, "must use the image's own USER, not override it"


def test_web_is_published_on_loopback_only(tmp_path):
    _, calls = run_smoke(tmp_path)
    web_run = [c for c in calls if c.startswith("docker run") and "helix-web" in c]
    assert len(web_run) == 1
    publishes = re.findall(r"(?:-p|--publish)[ =](\S+)", web_run[0])
    assert publishes == ["127.0.0.1::3000"]
    assert "--user" not in web_run[0]


def test_web_container_is_removed_even_when_a_check_fails(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_EVIL_CODE="200")
    assert proc.returncode != 0
    assert any(re.match(r"docker rm -f\b.*helix-image-smoke-web", c) for c in calls)


@pytest.mark.parametrize("user", ["root", "0", "0:0", "", "helix", "10001:0x"])
def test_rejects_root_non_numeric_or_missing_user(tmp_path, user):
    proc, _ = run_smoke(tmp_path, FAKE_USER=user)
    assert proc.returncode != 0
    assert "user" in (proc.stdout + proc.stderr).lower()


def test_rejects_a_go_service_that_keeps_running_without_its_dependencies(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_GO_EXIT="124")
    assert proc.returncode != 0
    assert "fail" in (proc.stdout + proc.stderr).lower()


def test_rejects_a_go_service_that_exits_zero_without_services(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_GO_EXIT="0")
    assert proc.returncode != 0


def test_rejects_a_dashboard_that_serves_an_untrusted_host(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_EVIL_CODE="200")
    assert proc.returncode != 0
    assert "host" in (proc.stdout + proc.stderr).lower()


def test_rejects_a_dashboard_published_beyond_loopback(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_PORT_ADDR="0.0.0.0:49153")
    assert proc.returncode != 0
    assert "loopback" in (proc.stdout + proc.stderr).lower()


def test_rejects_a_dashboard_running_as_root(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_EXEC_UID="0")
    assert proc.returncode != 0


def test_rejects_a_dashboard_that_never_becomes_ready(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_GOOD_CODE="000")
    assert proc.returncode != 0
    assert "ready" in (proc.stdout + proc.stderr).lower()
