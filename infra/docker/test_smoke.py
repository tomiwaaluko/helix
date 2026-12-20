"""Shell tests for scripts/image_smoke.sh against a fake docker and curl (no daemon, no network)."""

import os
import re
import subprocess
import time
from pathlib import Path

import gitbash
import pytest

ROOT = Path(__file__).parent.parent.parent
SCRIPT = ROOT / "scripts" / "image_smoke.sh"
BASH = gitbash.find_bash()
pytestmark = pytest.mark.skipif(
    BASH is None,
    reason="needs a POSIX bash (on Windows Git Bash; set HELIX_GIT_BASH to override)",
)
HEX64 = re.compile(r"^[0-9a-f]{64}$")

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
    n=$(( $(cat "$FAKE_STATE/_count" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$FAKE_STATE/_count"
    id=$(printf '%064x' "$n")
    stored="$*"
    key=io.helix.image-smoke
    [ -z "${FAKE_STRIP_LABEL:-}" ] || stored="${stored//$key=/$key=foreign-}"
    echo "$stored" > "$FAKE_STATE/$id"
    if [ -n "${FAKE_CREATE_AMBIGUOUS:-}" ] && [ "$n" = 1 ]; then
      echo "context deadline exceeded" >&2
      exit 1
    fi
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
  ps)
    id=""; lab=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --filter) case "$2" in id=*) id="${2#id=}" ;; label=*) lab="${2#label=}" ;; esac; shift ;;
      esac
      shift
    done
    if [ -z "$id" ] && [ -n "$lab" ]; then
      n=$(( $(cat "$FAKE_STATE/_psl" 2>/dev/null || echo 0) + 1 ))
      echo "$n" > "$FAKE_STATE/_psl"
      [ "${FAKE_PS_FAIL:-}" != always ] || { echo "daemon busy" >&2; exit 1; }
      [ "$n" -gt "${FAKE_PS_FAIL_FIRST:-0}" ] || { echo "daemon busy" >&2; exit 1; }
      [ "$n" -gt "${FAKE_PS_DELAY:-0}" ] || exit 0
    elif [ -n "$id" ] && [ -n "${FAKE_PS_ID_FAIL_FIRST:-}" ] && [ ! -e "$FAKE_STATE/_psid" ]; then
      : > "$FAKE_STATE/_psid"; echo "daemon busy" >&2; exit 1
    fi
    for f in "$FAKE_STATE"/[0-9a-f]*[0-9a-f]; do
      [ -f "$f" ] || continue
      cid=$(basename "$f")
      [ ! -e "$FAKE_STATE/removed/$cid" ] || continue
      [ -z "$id" ] || [ "$cid" = "$id" ] || continue
      if [ -n "$lab" ]; then grep -Eq -- "--label ${lab}( |\$)" "$f" || continue; fi
      echo "$cid"
    done
    exit 0 ;;
  rm)
    id="${@: -1}"
    [ "${FAKE_RM_FAIL:-}" != always ] || { echo "removal in progress" >&2; exit 1; }
    if [ -n "${FAKE_RM_FAIL_FIRST:-}" ] && [ ! -e "$FAKE_STATE/rmtried/$id" ]; then
      mkdir -p "$FAKE_STATE/rmtried"; : > "$FAKE_STATE/rmtried/$id"
      echo "removal in progress" >&2; exit 1
    fi
    mkdir -p "$FAKE_STATE/removed"; : > "$FAKE_STATE/removed/$id"
    exit 0 ;;
  stop|logs|kill) exit 0 ;;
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
        # Git Bash puts its own /usr/bin ahead of PATH additions, so a fake `timeout` on PATH is
        # never found by name: select it (or the real one) explicitly, never by ambient lookup.
        "TIMEOUT_CMD": (bindir / "timeout").as_posix() if bad_timeout else "timeout",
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
        [BASH, SCRIPT.as_posix()], env=env, capture_output=True, text=True, timeout=120
    )
    return proc, log.read_text().splitlines()


def created_ids(calls: list[str], tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "state").iterdir() if HEX64.match(p.name))


def marked_removed(tmp_path: Path) -> list[str]:
    d = tmp_path / "state" / "removed"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def rm_calls(calls: list[str], cid: str) -> int:
    return sum(1 for c in calls if c == f"docker rm -f {cid}")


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
    assert "GNU timeout is required" in proc.stderr, "the fake timeout must have been selected"
    assert calls == []


def test_ambient_timeout_cmd_cannot_replace_the_pinned_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("TIMEOUT_CMD", "/nonexistent/timeout")
    proc, calls = run_smoke(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls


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


def run_ids(calls: list[str]) -> set[str]:
    return {
        m.group(1)
        for c in calls
        if c.startswith("docker create")
        and (m := re.search(r"--label io\.helix\.image-smoke=(\S+)", c))
    }


def test_every_container_carries_this_runs_ownership_label(tmp_path):
    _, calls = run_smoke(tmp_path)
    creates = [c for c in calls if c.startswith("docker create")]
    assert creates and all("--label io.helix.image-smoke=" in c for c in creates)
    ids = run_ids(calls)
    assert len(ids) == 1 and re.fullmatch(r"[0-9a-f]{16}", next(iter(ids)))


def test_each_run_gets_its_own_label_value(tmp_path):
    values = []
    for n in range(2):
        sub = tmp_path / str(n)
        sub.mkdir()
        _, calls = run_smoke(sub)
        values.append(run_ids(calls))
    assert values[0] != values[1]


def test_ownership_is_verified_before_every_removal(tmp_path):
    _, calls = run_smoke(tmp_path)
    for cid in created_ids(calls, tmp_path):
        rm_at = calls.index(f"docker rm -f {cid}")
        before = calls[:rm_at]
        assert any(
            c.startswith("docker ps") and f"id={cid}" in c and "label=io.helix.image-smoke=" in c
            for c in before
        ), f"no ownership check before removing {cid}"


def test_a_failed_removal_keeps_the_id_and_is_retried_until_it_succeeds(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_RM_FAIL_FIRST="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    ids = created_ids(calls, tmp_path)
    assert ids and marked_removed(tmp_path) == ids
    assert all(rm_calls(calls, i) >= 2 for i in ids)


def test_a_container_that_cannot_be_removed_is_reported_and_fails_the_run(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_RM_FAIL="always")
    ids = created_ids(calls, tmp_path)
    assert proc.returncode != 0, "a leaked container must not look like a pass"
    assert "image smoke checks passed" in proc.stdout
    for cid in ids:
        assert cid in proc.stderr and "UNRECOVERED" in proc.stderr
        assert 2 <= rm_calls(calls, cid) <= 5, "retries are bounded"
    assert marked_removed(tmp_path) == []


def test_it_refuses_to_remove_a_container_it_cannot_prove_it_owns(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_STRIP_LABEL="1")
    assert proc.returncode != 0
    assert not [c for c in calls if c.startswith("docker rm")], "never remove on a label mismatch"
    assert "refus" in output(proc)
    for cid in created_ids(calls, tmp_path):
        assert cid in proc.stderr


def test_a_create_whose_reply_was_lost_is_recovered_by_the_run_label(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_CREATE_AMBIGUOUS="1")
    assert proc.returncode != 0
    ids = created_ids(calls, tmp_path)
    assert len(ids) == 1, "the fake created exactly one container behind the failed reply"
    assert marked_removed(tmp_path) == ids
    assert any(c.startswith("docker ps") and "label=io.helix.image-smoke=" in c for c in calls)


@pytest.mark.parametrize(
    "var", ["SMOKE_TIMEOUT", "CALL_TIMEOUT", "KILL_GRACE", "WEB_READY_TIMEOUT"]
)
@pytest.mark.parametrize("value", ["0", "00", "0s", "-1", "1.5", "abc"])
def test_zero_or_malformed_deadlines_are_rejected_before_any_docker_call(tmp_path, var, value):
    proc, calls = run_smoke(tmp_path, **{var: value})
    assert proc.returncode != 0
    assert var in proc.stderr and "positive integer" in proc.stderr
    assert calls == []


def listings(calls: list[str]) -> list[str]:
    """Run-label discovery calls: a docker ps filtered by label only, never by container ID."""
    return [c for c in calls if c.startswith("docker ps") and "label=" in c and "id=" not in c]


def run_label(proc: subprocess.CompletedProcess) -> str:
    m = re.search(r"run id: ([0-9a-f]{16})", proc.stdout)
    assert m, proc.stdout
    return f"{LABEL_KEY}={m.group(1)}"


LABEL_KEY = "io.helix.image-smoke"


def assert_recovered(proc, calls, tmp_path):
    ids = created_ids(calls, tmp_path)
    assert len(ids) == 1, "the fake created exactly one container behind the failed reply"
    assert marked_removed(tmp_path) == ids
    rm_at = calls.index(f"docker rm -f {ids[0]}")
    assert any(
        c.startswith("docker ps") and f"id={ids[0]}" in c and f"label={LABEL_KEY}=" in c
        for c in calls[:rm_at]
    ), "the per-ID ownership check must precede the removal of a recovered container"
    assert "UNCONFIRMED" not in proc.stderr


def test_a_transient_listing_failure_is_retried_and_the_container_recovered(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_CREATE_AMBIGUOUS="1", FAKE_PS_FAIL_FIRST="1")
    assert proc.returncode != 0, "the failed create still fails the run"
    assert len(listings(calls)) == 2, "one failed listing, one that succeeds"
    assert_recovered(proc, calls, tmp_path)


def test_a_persistent_listing_failure_is_bounded_and_reported_by_run_label(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_CREATE_AMBIGUOUS="1", FAKE_PS_FAIL="always")
    assert proc.returncode != 0
    assert len(listings(calls)) == 3, "discovery stays inside the bounded cleanup budget"
    assert "UNCONFIRMED" in proc.stderr
    assert f"docker ps -a --filter label={run_label(proc)}" in proc.stderr
    assert not [c for c in calls if c.startswith("docker rm")], "nothing unverified is removed"


def test_a_listing_failure_after_a_clean_run_is_still_surfaced(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_PS_FAIL="always")
    assert proc.returncode != 0
    assert "UNCONFIRMED" in proc.stderr
    assert len(listings(calls)) == 3


def test_delayed_visibility_is_polled_until_the_container_appears(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_CREATE_AMBIGUOUS="1", FAKE_PS_DELAY="2")
    assert proc.returncode != 0
    assert len(listings(calls)) == 3, "two empty listings, then the container is visible"
    assert_recovered(proc, calls, tmp_path)


def test_visibility_beyond_the_budget_is_reported_not_assumed_absent(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_CREATE_AMBIGUOUS="1", FAKE_PS_DELAY="10")
    assert proc.returncode != 0
    assert len(listings(calls)) == 3
    assert "UNCONFIRMED" in proc.stderr and f"label={run_label(proc)}" in proc.stderr
    assert marked_removed(tmp_path) == []


def test_a_refused_create_with_nothing_to_find_is_also_reported_as_unconfirmed(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_CREATE_FAIL="1")
    assert proc.returncode != 0
    assert len(listings(calls)) == 3
    assert "UNCONFIRMED" in proc.stderr


def test_a_failed_per_id_ownership_check_keeps_the_id_and_is_retried(tmp_path):
    proc, calls = run_smoke(tmp_path, FAKE_PS_ID_FAIL_FIRST="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    ids = created_ids(calls, tmp_path)
    assert ids and marked_removed(tmp_path) == ids


def test_a_clean_run_needs_only_one_listing(tmp_path):
    proc, calls = run_smoke(tmp_path)
    assert proc.returncode == 0
    assert len(listings(calls)) == 1
