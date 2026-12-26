"""Per-run ownership, Docker endpoint pinning and scoped cleanup for the sandbox rehearsal.

One rehearsal owns the sandbox at a time. Acquiring it creates a lock file with
O_EXCL, a private run directory (fresh secrets, owner record) and a unique compose
project, so a second run, `--down` or an exit trap can never act on another run's
resources. Nothing here talks to Docker except through the injected runner, and owner
liveness is decided here from a recorded process identity, never from a caller's claim.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import audit
import procinfo

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
Prepare = Callable[[Path, str], Mapping[str, str]]
Probe = Callable[[int], procinfo.ProcState]

COMPOSE_FILES = ("infra/compose/docker-compose.yml", "infra/sandbox/compose.sandbox.yml")
LOCAL_IMAGES_FILE = "infra/sandbox/compose.local-images.yml"
MIN_COMPOSE = (2, 24, 4)
RUN_LABEL = "io.helix.sandbox.run"
PROJECT_LABEL = "com.docker.compose.project"
RUN_ID_RE = re.compile(r"^[0-9a-f]{12}$")
DOCKER_OVERRIDES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS",
)
PIPE_PATH_RE = re.compile(r"^//\./pipe/[A-Za-z0-9][A-Za-z0-9_.-]*$")
UNSAFE_CHARS_RE = re.compile(r"[\s\\\x00-\x1f\x7f]")


class SandboxError(Exception):
    pass


def project_name(run_id: str) -> str:
    return f"helix-sbx-{run_id}"


def compose_args(env_file: Path | str, project: str, *, local_images: bool = False) -> list[str]:
    cmd = [
        "docker",
        "compose",
        "-p",
        project,
        "--project-directory",
        ".",
        "--env-file",
        str(env_file),
    ]
    for f in (*COMPOSE_FILES, *((LOCAL_IMAGES_FILE,) if local_images else ())):
        cmd += ["-f", f]
    return cmd


def compose_subcommand(args: Sequence[str]) -> str:
    """The compose subcommand, skipping global flags such as `--profile '*'`."""
    it = iter(args)
    for arg in it:
        if arg in ("--profile", "-p", "--project-name", "--env-file", "-f", "--file"):
            next(it, None)
        elif not arg.startswith("-"):
            return arg
    return ""


def compose_meets_minimum(text: str) -> bool:
    nums = tuple(int(n) for n in re.findall(r"\d+", text.split("-", 1)[0])[:3])
    return bool(nums) and nums + (0,) * (3 - len(nums)) >= MIN_COMPOSE


# ── environment ──


def scrubbed_env(environ: Mapping[str, str]) -> dict[str, str]:
    """Environment for docker compose: the run's env file is the only source of sandbox inputs."""
    drop = (
        set(audit.REQUIRED_SECRETS)
        | set(audit.REQUIRED_SETTINGS)
        | {
            "HELIX_HOLDOUT_UNLOCK",
            "HELIX_TASKS_MAX_BYTES",
        }
    )
    return {
        k: v
        for k, v in environ.items()
        if not k.startswith(("COMPOSE_", "SANDBOX_")) and k not in drop
    }


def pinned_env(
    environ: Mapping[str, str], endpoint: str, platform: str = sys.platform
) -> dict[str, str]:
    validate_endpoint(endpoint, platform)
    env = {k: v for k, v in scrubbed_env(environ).items() if k not in DOCKER_OVERRIDES}
    env["DOCKER_HOST"] = endpoint
    return env


# ── Docker endpoint ──


def _not_local(endpoint: str, why: str) -> SandboxError:
    return SandboxError(f"docker endpoint {endpoint!r} is not a local {why}; refusing to run")


def validate_endpoint(endpoint: str, platform: str = sys.platform) -> str:
    """Accept only a local endpoint, judged on the parsed URL and before any daemon call.

    Windows: only `npipe:////./pipe/<name>` (the local `.` pipe host; a pipe on another
    machine or any path trickery is refused). Elsewhere: only an absolute `unix://` socket
    path with no host, query or `..` segment.
    """
    if not endpoint:
        raise SandboxError("could not resolve a local docker endpoint")
    if UNSAFE_CHARS_RE.search(endpoint):
        raise _not_local(endpoint, "endpoint (whitespace, backslash or control character)")
    try:
        parts = urlsplit(endpoint)
        host, port, user = parts.hostname, parts.port, parts.username
    except ValueError:
        raise _not_local(endpoint, "endpoint (unparseable)") from None
    if parts.netloc or host or port or user or parts.query or parts.fragment:
        raise _not_local(endpoint, "socket or pipe (it names a host, user, query or fragment)")
    if platform == "win32":
        if parts.scheme != "npipe" or not PIPE_PATH_RE.match(parts.path):
            raise _not_local(endpoint, "Windows named pipe (expected npipe:////./pipe/<name>)")
    else:
        segments = parts.path.split("/")
        if parts.scheme != "unix" or not parts.path.startswith("/") or ".." in segments:
            raise _not_local(endpoint, "unix socket (expected unix:///absolute/path)")
    return endpoint


def resolve_endpoint(
    environ: Mapping[str, str], runner: Runner, platform: str = sys.platform
) -> tuple[str, str]:
    """Resolve the one endpoint the docker CLI would use, then require it to be local.

    Docker CLI 29.4.3 precedence (checked against the installed CLI): DOCKER_HOST overrides
    everything, including DOCKER_CONTEXT; otherwise the effective context (DOCKER_CONTEXT,
    then the configured current context) decides. Only CLI-side `context` commands run
    here, never a daemon call, and a DOCKER_HOST is validated before any command at all.
    """
    host = environ.get("DOCKER_HOST", "")
    if host:
        return validate_endpoint(host, platform), "DOCKER_HOST"
    name = runner(["docker", "context", "show"]).stdout.strip()
    inspect = runner(
        ["docker", "context", "inspect", name, "--format", "{{.Endpoints.docker.Host}}"]
    )
    return validate_endpoint(inspect.stdout.strip(), platform), f"context {name}"


# ── run ownership ──


@dataclass(frozen=True)
class Run:
    run_id: str
    token: str
    env_file: Path
    endpoint: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _lock_path(local: Path) -> Path:
    return local / "rehearsal.lock"


def read_lock(local: Path) -> dict[str, Any] | None:
    try:
        data: dict[str, Any] = json.loads(_lock_path(local).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return data


def _rmtree(path: Path, *, quiet: bool = False) -> None:
    """rmtree that also removes the read-only files of a staged pack (Windows refuses them)."""

    def force(func: Callable[[str], object], target: str, _exc: BaseException) -> None:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        func(target)

    if not path.exists():
        return
    try:
        shutil.rmtree(path, onexc=force)
    except OSError:
        if not quiet:
            raise


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def acquire(
    local: Path,
    owner_pid: int,
    endpoint: str,
    *,
    probe: Probe = procinfo.probe_process,
    platform: str = sys.platform,
    prepare: Prepare | None = None,
    local_images: bool = False,
) -> Run:
    """Take exclusive ownership of the sandbox, or raise without touching anything.

    The owner process must be identifiable now (present, with a start token), otherwise its
    death could never be established later and the run would be unrecoverable.
    """
    validate_endpoint(endpoint, platform)
    state = probe(owner_pid) if valid_pid(owner_pid) else procinfo.ProcState("unknown")
    if state.state != "present" or not valid_start(state.start):
        raise SandboxError(
            f"cannot establish the identity of owner process {owner_pid} ({state.state}); "
            "refusing to take the sandbox"
        )
    run_id, token = secrets.token_hex(6), secrets.token_hex(16)
    identity = {"owner_pid": owner_pid, "owner_start": state.start, "created": _now()}
    local.mkdir(parents=True, exist_ok=True)
    try:
        _write_private(_lock_path(local), json.dumps({"run_id": run_id, **identity}))
    except FileExistsError:
        held = read_lock(local) or {}
        raise SandboxError(
            f"sandbox is owned by run {held.get('run_id', '?')} (pid {held.get('owner_pid', '?')}, "
            f"since {held.get('created', '?')}); wait for it, or after it has exited run "
            "`bash infra/sandbox/rehearse.sh --down`"
        ) from None
    run_dir = local / "runs" / run_id
    try:
        run_dir.mkdir(parents=True)
        env = audit.generate_env()
        env["SANDBOX_RUN_ID"] = run_id
        if local_images:
            env["SANDBOX_LOCAL_IMAGES"] = "1"
        if prepare is not None:
            env.update(prepare(run_dir, run_id))
        _write_private(run_dir / "sandbox.env", audit.render_env(env))
        owner = {
            "run_id": run_id,
            "token": token,
            "endpoint": endpoint,
            "state": "active",
            **identity,
        }
        _write_private(run_dir / "owner.json", json.dumps(owner))
    except BaseException:
        _rmtree(run_dir, quiet=True)
        _lock_path(local).unlink(missing_ok=True)
        raise
    return Run(run_id, token, run_dir / "sandbox.env", endpoint)


def _owner(env_file: Path) -> dict[str, Any] | None:
    try:
        data: dict[str, Any] = json.loads((env_file.parent / "owner.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return data


def bind_run_dir(local: Path, env_file: Path) -> Path:
    """The canonical directory of the run that holds the sandbox, proven before a seed claim.

    The supplied env file must be exactly `<local>/runs/<its SANDBOX_RUN_ID>/sandbox.env`
    (resolved, no link on the way), the active lock must name that run, and the ownership
    record beside it must name the same run, be active and carry the lock's owner identity.
    Anything else (a copy elsewhere, another run's id, no lock) is refused.
    """
    runs = local / "runs"
    for path in (env_file, env_file.parent, runs):
        if path.is_symlink():
            raise SandboxError(f"{path}: is a link; refusing to treat it as the acquired run")
    try:
        env = audit.parse_env(env_file.read_text())
    except OSError:
        raise SandboxError(f"{env_file}: cannot be read as the acquired run's env file") from None
    run_id = env.get("SANDBOX_RUN_ID", "")
    if not RUN_ID_RE.match(run_id):
        raise SandboxError(f"{env_file}: SANDBOX_RUN_ID is missing or malformed")
    expected = runs / run_id / "sandbox.env"
    try:
        same = env_file.resolve(strict=True) == expected.resolve(strict=True)
    except OSError:
        same = False
    if not same:
        raise SandboxError(f"{env_file} is not the acquired run's own {expected.name} for {run_id}")
    lock = read_lock(local)
    if lock is None or lock.get("run_id") != run_id:
        raise SandboxError(f"run {run_id} does not hold the sandbox lock")
    owner = _owner(expected)
    if (
        owner is None
        or owner.get("run_id") != run_id
        or owner.get("state") != "active"
        or owner.get("owner_pid") != lock.get("owner_pid")
        or owner.get("owner_start") != lock.get("owner_start")
    ):
        raise SandboxError(f"run {run_id} has no active ownership record matching the lock")
    return expected.resolve(strict=True).parent


def pinned_endpoint(env_file: Path) -> str | None:
    owner = _owner(env_file)
    return str(owner["endpoint"]) if owner else None


# ── serialized cleanup ──


def _lock_nonblocking(f: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(f: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def cleanup_guard(local: Path) -> Iterator[None]:
    """Exclusive, non-blocking, OS-level lock: at most one cleanup or recovery at a time.

    The lock dies with the process, so a crashed cleanup never wedges the next one.
    """
    local.mkdir(parents=True, exist_ok=True)
    with open(local / "cleanup.lock", "a+b") as f:
        f.write(b"x")
        f.flush()
        try:
            _lock_nonblocking(f)
        except OSError:
            raise SandboxError("another sandbox cleanup is in progress") from None
        try:
            yield
        finally:
            _unlock(f)


START_TOKEN_RE = re.compile(r"[0-9A-Za-z](?:[0-9A-Za-z :._-]{0,62}[0-9A-Za-z])?")


def valid_pid(value: object) -> bool:
    """A pid that fits a Windows DWORD, so it can never wrap onto another process."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= procinfo.MAX_PID


def valid_start(value: object) -> bool:
    """A process start token is a short printable string: digits, a date, never a number."""
    return isinstance(value, str) and START_TOKEN_RE.fullmatch(value) is not None


def owner_liveness(lock: Mapping[str, Any], owner: Mapping[str, Any], probe: Probe) -> str:
    """'alive' | 'dead' | 'unknown' | 'malformed' | 'disagree', from the recorded identity.

    Each record is validated on its own first: records that agree with each other but hold
    a non-string or odd start token, or a bad pid, are still malformed and never trusted.
    """
    for record in (lock, owner):
        if not valid_pid(record.get("owner_pid")) or not valid_start(record.get("owner_start")):
            return "malformed"
    for key in ("owner_pid", "owner_start"):
        if lock[key] != owner[key]:
            return "disagree"
    state = probe(owner["owner_pid"])
    if state.state == "missing":
        return "dead"
    if state.state != "present" or not valid_start(state.start):
        return "unknown"
    return "alive" if state.start == owner["owner_start"] else "dead"


_LIST = {
    "ps": ["ps", "-a", "-q"],
    "volume": ["volume", "ls", "--format", "{{.Name}}"],
    "network": ["network", "ls", "--format", "{{.Name}}"],
}


def _list(runner: Runner, kind: str, *filters: str) -> tuple[set[str], str]:
    cmd = ["docker", *_LIST[kind]]
    for f in filters:
        cmd += ["--filter", f]
    proc = runner(cmd)
    if proc.returncode != 0:
        return set(), f"cannot list {kind} resources for {' '.join(filters)}"
    return set(proc.stdout.split()), ""


def _ids(runner: Runner, kind: str, label: str) -> tuple[set[str], str]:
    return _list(runner, kind, f"label={label}")


def _named(runner: Runner, kind: str, project: str) -> tuple[set[str], str]:
    """Volumes or networks whose name is one this project would use (`<project>_...`),
    whatever their labels are. The name filter is a substring match, so re-check the prefix."""
    found, err = _list(runner, kind, f"name={project}_")
    return {n for n in found if n.startswith(f"{project}_")}, err


def _remove_owned_leftovers(
    runner: Runner, kind: str, run_label: str, project_label: str
) -> list[str]:
    """Remove, by exact name, the volumes or networks that carry BOTH this run's label and
    its project label (two separate listings, intersected here). Anything with only one of
    the two, or none, is not provably ours and is left alone; the final checks report it."""
    in_run, err1 = _ids(runner, kind, run_label)
    in_project, err2 = _ids(runner, kind, project_label)
    errors = [e for e in (err1, err2) if e]
    for rid in sorted(in_run & in_project):
        proc = runner(["docker", kind, "rm", rid])
        if proc.returncode != 0:
            errors.append(f"could not remove owned {kind} {rid}: {proc.stderr.strip()[:200]}")
    return errors


def cleanup_run(
    local: Path,
    run_id: str,
    runner: Runner,
    *,
    token: str | None = None,
    recover: bool = False,
    probe: Probe = procinfo.probe_process,
) -> list[str]:
    """Remove exactly this run's resources. Returns errors; an empty list means fully clean.

    Two ways to prove the right to clean up:
    - `token`: the owner's own secret from run-acquire. Works while the owner is alive.
    - `recover`: no secret; allowed only if the recorded owner process is definitively gone,
      which is decided here from a fresh probe (ambiguity refuses).
    Every attempt, whichever way, runs under one OS-level guard, so recoveries and owner
    cleanups can never interleave.
    """
    try:
        with cleanup_guard(local):
            return _cleanup_locked(local, run_id, runner, token, recover, probe)
    except SandboxError as e:
        return [str(e)]


def _cleanup_locked(
    local: Path, run_id: str, runner: Runner, token: str | None, recover: bool, probe: Probe
) -> list[str]:
    if not RUN_ID_RE.match(run_id):
        return [f"invalid run id {run_id!r}"]
    lock = read_lock(local)
    if lock is None or lock.get("run_id") != run_id:
        return [f"run {run_id} does not hold the sandbox lock; nothing was removed"]
    run_dir = local / "runs" / run_id
    env_file = run_dir / "sandbox.env"
    owner = _owner(env_file)
    if owner is None:
        return [f"run {run_id} has no ownership record; nothing was removed"]
    if token is not None:
        if not hmac.compare_digest(token, str(owner.get("token", ""))):
            return [f"token for run {run_id} does not match; nothing was removed"]
    elif recover:
        verdict = owner_liveness(lock, owner, probe)
        if verdict == "malformed":
            return [f"owner identity record of run {run_id} is malformed; recovery refused"]
        if verdict == "disagree":
            return [f"lock and owner record of run {run_id} disagree about the owner; refusing"]
        if verdict == "alive":
            return [f"owner of run {run_id} is still alive; recovery refused"]
        if verdict != "dead":
            return [f"owner liveness of run {run_id} cannot be established; recovery refused"]
    else:
        return [f"no proof of ownership for run {run_id} (give its token, or --recover)"]

    project = project_name(run_id)
    run_label = f"{RUN_LABEL}={run_id}"
    errors: list[str] = []
    for kind in ("ps", "volume", "network"):
        in_project, err1 = _ids(runner, kind, f"{PROJECT_LABEL}={project}")
        ours, err2 = _ids(runner, kind, run_label)
        errors += [e for e in (err1, err2) if e]
        foreign = sorted(in_project - ours)
        if foreign:
            errors.append(f"foreign {kind} resources in project {project}: {', '.join(foreign)}")
        if kind != "ps":
            named, err3 = _named(runner, kind, project)
            if err3:
                errors.append(err3)
            stray = sorted(named - (in_project & ours) - set(foreign))
            if stray:
                errors.append(
                    f"{kind} at a configured name without both ownership labels "
                    f"(never deleted): {', '.join(stray)}"
                )
    if errors:
        return errors + ["compose down was not run"]

    # `--profile '*'` so containers and networks of profile-gated services (tlsgen, verifier)
    # are taken down too. There is deliberately no `-v`: compose would delete any volume
    # at a configured name, labelled or not. Volumes are removed below, one by one, and only
    # after both ownership labels have been matched.
    down = runner([*compose_args(env_file, project), "--profile", "*", "down", "--remove-orphans"])
    if down.returncode != 0:
        errors.append(f"compose down failed (exit {down.returncode}): {down.stderr.strip()[:200]}")
    for kind in ("volume", "network"):
        errors += _remove_owned_leftovers(runner, kind, run_label, f"{PROJECT_LABEL}={project}")
    for kind in ("ps", "volume", "network"):
        for label in (run_label, f"{PROJECT_LABEL}={project}"):
            left, err = _ids(runner, kind, label)
            if err:
                errors.append(err)
            if left:
                errors.append(f"leftover {kind} after cleanup: {', '.join(sorted(left))}")
    for kind in ("volume", "network"):
        named, err = _named(runner, kind, project)
        if err:
            errors.append(err)
        if named:
            errors.append(
                f"{kind} still at a configured name after cleanup (never deleted without "
                f"both ownership labels): {', '.join(sorted(named))}"
            )
    if errors:
        owner["state"] = "cleanup-failed"
        (run_dir / "owner.json").write_text(json.dumps(owner))
        return errors

    _rmtree(run_dir)
    _lock_path(local).unlink(missing_ok=True)
    return []
