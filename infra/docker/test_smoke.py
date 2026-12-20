"""Shell tests for scripts/image_smoke.sh against a fake docker and curl (no daemon, no network)."""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.parent
SCRIPT = ROOT / "scripts" / "image_smoke.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash not installed")

FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_LOG"
cmd="$1"
shift
case "$cmd" in
  image)
    fmt=""; img=""
    while [ $# -gt 0 ]; do
      case "$1" in --format) fmt="$2"; shift ;; inspect) ;; *) img="$1" ;; esac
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
  create)
    [ -z "${FAKE_CREATE_FAIL:-}" ] || { echo "create refused" >&2; exit 1; }
    n=$(( $(cat "$FAKE_STATE/count" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$FAKE_STATE/count"
    id=$(printf '%064x' "$n")
    echo "$*" > "$FAKE_STATE/$id"
    echo "$id"
    exit 0 ;;
  start)
    attach=""
    [ "$1" = "-a" ] && { attach=1; shift; }
    id="$1"
    [ -f "$FAKE_STATE/$id" ] || { echo "no such container" >&2; exit 1; }
    [ -n "$attach" ] || { echo "$id"; exit 0; }
    args=$(cat "$FAKE_STATE/$id")
    case "$args" in
      *"--entrypoint ls"*) echo "202606150001_initial_schema.up.sql"; echo "clickhouse"; exit 0 ;;
      *"--entrypoint id"*) echo "${FAKE_RUN_UID:-10001}"; exit 0 ;;
    esac
    [ "${FAKE_GO_EXIT:-1}" != hang ] || exec sleep 60
    case "$args" in
      *collector*) echo '{"level":"ERROR","msg":"clickhouse connect failed"}' ;;
      *HELIX_API_TOKEN*) echo '{"level":"ERROR","msg":"migrations failed"}' ;;
      *) echo '{"level":"ERROR","msg":"config error"}' ;;
    esac
    exit "${FAKE_GO_EXIT:-1}" ;;
  port) echo "${FAKE_PORT_ADDR:-127.0.0.1:49153}"; exit 0 ;;
  exec) echo "${FAKE_EXEC_UID:-10001}"; exit 0 ;;
  rm|stop|logs|kill) exit 0 ;;
esac
exit 0
"""

FAKE_CURL = r"""#!/usr/bin/env bash
echo "curl $*" >> "$FAKE_LOG"
out=""; host=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -H) case "$2" in [Hh]ost:*) host="${2#*: }" ;; esac; shift ;;
  esac
  shift
done
case "$host" in
  localhost*|127.0.0.1*) code="${FAKE_GOOD_CODE:-307}"; body="" ;;
  *) code="${FAKE_EVIL_CODE:-403}"; body='{"error":"forbidden: untrusted host"}' ;;
esac
[ -n "$out" ] && printf '%s' "$body" > "$out"
printf '%s' "$code"
"""

BAD_TIMEOUT = "#!/usr/bin/env bash\necho 'not GNU timeout' >&2\nexit 125\n"

# Assembled so this file does not itself spell the header a probe would send.
CRAFTED_HEADER = "x-middleware" + "-subrequest"


def run_smoke(
    tmp_path: Path, bad_timeout: bool = False, **fake_env: str
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL)):
        (bindir / name).write_text(body, newline="\n")
        (bindir / name).chmod(0o755)
    if bad_timeout:
        (bindir / "timeout").write_text(BAD_TIMEOUT, newline="\n")
        (bindir / "timeout").chmod(0o755)
    log = tmp_path / "calls.log"
    log.write_text("")
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        # Pinned to the fakes whatever the caller's environment says.
        "DOCKER": (bindir / "docker").as_posix(),
        "CURL": (bindir / "curl").as_posix(),
        "FAKE_LOG": log.as_posix(),
        "FAKE_STATE": state.as_posix(),
        "WEB_READY_TIMEOUT": "5",
        "SMOKE_TIMEOUT": "20",
        "KILL_GRACE": "1",
        **fake_env,
    }
    for ambient in ("IMAGE_TAG", "ORCHESTRATOR_IMAGE", "COLLECTOR_IMAGE", "WEB_IMAGE"):
        env.pop(ambient, None)
    proc = subprocess.run(
        [BASH, SCRIPT.as_posix(), *[]], env=env, capture_output=True, text=True, timeout=120
    )
    return proc, log.read_text().splitlines()


def created_ids(calls: list[str], tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "state").iterdir() if p.name != "count")


def removed_ids(calls: list[str]) -> list[str]:
    return [m.group(1) for c in calls if (m := re.fullmatch(r"docker rm -f ([0-9a-f]{64})", c))]


def output(proc: subprocess.CompletedProcess) -> str:
    return (proc.stdout + proc.stderr).lower()


def test_script_parses_and_is_executable_by_bash():
    assert subprocess.run([BASH, "-n", SCRIPT.as_posix()]).returncode == 0
    assert SCRIPT.read_text().splitlines()[0] == "#!/usr/bin/env bash"
    assert "set -euo pipefail" in SCRIPT.read_text()


def test_happy_path_passes_and_exercises_every_image(tmp_path):
    proc, calls = run_smoke(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    joined = "\n".join(calls)
    for image in ("helix-orchestrator:local", "helix-collector:local", "helix-web:local"):
        assert image in joined
    assert "host=evil.example" in joined.replace("Host: ", "host=")


def test_never_builds_pulls_pushes_or_logs_in(tmp_path):
    _, calls = run_smoke(tmp_path)
    assert not [c for c in calls if re.match(r"docker (build|buildx|push|login|pull|tag|run)\b", c)]


def test_ambient_docker_and_curl_variables_cannot_replace_the_fakes(tmp_path, monkeypatch):
    # run_smoke pins DOCKER and CURL; poison the parent environment to prove it.
    monkeypatch.setenv("DOCKER", "/nonexistent/real-docker")
    monkeypatch.setenv("CURL", "/nonexistent/real-curl")
    proc, calls = run_smoke(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls


def test_every_container_is_created_without_implicit_pulls(tmp_path):
    _, calls = run_smoke(tmp_path)
    creates = [c for c in calls if c.startswith("docker create")]
    assert len(creates) >= 6
    assert all("--pull never" in c for c in creates)


def test_go_containers_run_with_no_network_read_only_and_dropped_caps(tmp_path):
    _, calls = run_smoke(tmp_path)
    go = [c for c in calls if c.startswith("docker create") and re.search(r"helix-(orch|coll)", c)]
    fail_fast = [c for c in go if "--entrypoint" not in c]
    assert len(fail_fast) == 3  # orchestrator without token and without Postgres, collector
    for c in go:
        assert "--network none" in c
        assert "--read-only" in c
        assert "--cap-drop ALL" in c
        assert "no-new-privileges" in c
        assert "--user" not in c, "must use the image's own USER, not override it"


def test_web_is_published_on_loopback_only(tmp_path):
    _, calls = run_smoke(tmp_path)
    web = [c for c in calls if c.startswith("docker create") and "helix-web" in c]
    assert len(web) == 1
    assert re.findall(r"(?:-p|--publish)[ =](\S+)", web[0]) == ["127.0.0.1::3000"]
    assert "--user" not in web[0] and "--network host" not in web[0]


def test_curl_connects_directly_to_loopback_ignoring_proxies_and_curlrc(tmp_path):
    _, calls = run_smoke(tmp_path)
    curls = [c for c in calls if c.startswith("curl ")]
    assert curls
    for c in curls:
        assert c.startswith("curl -q "), "-q must come first or curl reads ~/.curlrc"
        assert "--noproxy *" in c
        assert re.search(r"http://127\.0\.0\.1:\d+/", c)
        assert len(re.findall(r"(?:^| )-H ", c)) == 1, "only the Host header is sent"


def test_only_ordinary_host_checks_are_made(tmp_path):
    _, calls = run_smoke(tmp_path)
    hosts = [
        m.group(1) for c in calls if c.startswith("curl ") and (m := re.search(r"Host: (\S+)", c))
    ]
    names = {h.rsplit(":", 1)[0] for h in hosts}
    assert names == {"localhost", "evil.example", "192.168.1.20"}


def test_no_crafted_bypass_probe_appears_anywhere_we_own():
    owned = [
        *Path(__file__).parent.glob("*.py"),
        *Path(__file__).parent.glob("*.md"),
        *Path(__file__).parent.glob("Dockerfile*"),
        ROOT / "scripts" / "image_smoke.sh",
        ROOT / "scripts" / "image_build.sh",
        ROOT / "Makefile",
    ]
    assert len(owned) > 8
    hits = [str(p) for p in owned if CRAFTED_HEADER in p.read_text(encoding="utf-8").lower()]
    assert hits == []


def test_cleanup_removes_exactly_the_containers_this_run_created(tmp_path):
    proc, calls = run_smoke(tmp_path)
    assert proc.returncode == 0
    ids = created_ids(calls, tmp_path)
    assert len(ids) >= 6
    assert sorted(removed_ids(calls)) == ids
    other_rm = [
        c
        for c in calls
        if c.startswith("docker rm") and c not in {f"docker rm -f {i}" for i in ids}
    ]
    assert other_rm == [], "never remove by name or pattern"


def test_cleanup_still_runs_when_a_check_fails(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_EVIL_CODE="200")
    assert proc.returncode != 0
    ids = created_ids(calls, tmp_path)
    assert ids and sorted(removed_ids(calls)) == ids


def test_nothing_is_removed_when_nothing_was_created(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_CREATE_FAIL="1")
    assert proc.returncode != 0
    assert not [c for c in calls if c.startswith("docker rm")]


def test_a_stuck_go_container_hits_a_hard_deadline_and_is_removed(tmp_path):
    started = time.monotonic()
    proc, calls = run_smoke(tmp_path, FAKE_GO_EXIT="hang", SMOKE_TIMEOUT="2")
    assert time.monotonic() - started < 40
    assert proc.returncode != 0
    assert "2s" in output(proc) or "deadline" in output(proc)
    ids = created_ids(calls, tmp_path)
    assert ids and sorted(removed_ids(calls)) == ids


def test_refuses_to_run_without_a_working_gnu_timeout(tmp_path):
    proc, calls = run_smoke(tmp_path, bad_timeout=True)
    assert proc.returncode != 0
    assert "timeout" in output(proc)
    assert not [c for c in calls if c.startswith("docker create")]


@pytest.mark.parametrize("user", ["root", "0", "0:0", "", "helix", "10001:0x"])
def test_rejects_root_non_numeric_or_missing_user(tmp_path, user):
    proc, _ = run_smoke(tmp_path, FAKE_USER=user)
    assert proc.returncode != 0
    assert "user" in output(proc)


def test_rejects_a_go_service_that_exits_zero_without_services(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_GO_EXIT="0")
    assert proc.returncode != 0


def test_rejects_a_dashboard_that_serves_an_untrusted_host(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_EVIL_CODE="200")
    assert proc.returncode != 0
    assert "host" in output(proc)


def test_rejects_a_dashboard_published_beyond_loopback(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_PORT_ADDR="0.0.0.0:49153")
    assert proc.returncode != 0
    assert "loopback" in output(proc)


def test_rejects_a_dashboard_running_as_root(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_EXEC_UID="0")
    assert proc.returncode != 0


def test_rejects_a_dashboard_that_never_becomes_ready(tmp_path):
    proc, _ = run_smoke(tmp_path, FAKE_GOOD_CODE="000")
    assert proc.returncode != 0
    assert "ready" in output(proc)
