"""Per-run ownership, Docker endpoint pinning and scoped cleanup for the sandbox rehearsal.

One rehearsal owns the sandbox at a time. Acquiring it creates a lock file with
O_EXCL, a private run directory (fresh secrets, owner record) and a unique compose
project, so a second run, `--down` or an exit trap can never act on another run's
resources. Nothing here talks to Docker except through the injected runner.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import audit

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]

COMPOSE_FILES = ("infra/compose/docker-compose.yml", "infra/sandbox/compose.sandbox.yml")
MIN_COMPOSE = (2, 24, 4)
RUN_LABEL = "io.helix.sandbox.run"
PROJECT_LABEL = "com.docker.compose.project"
RUN_ID_RE = re.compile(r"^[0-9a-f]{12}$")
LOCAL_SCHEMES = ("unix://", "npipe://")
DOCKER_OVERRIDES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS",
)


class SandboxError(Exception):
    pass


def project_name(run_id: str) -> str:
    return f"helix-sbx-{run_id}"


def compose_args(env_file: Path | str, project: str) -> list[str]:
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
    for f in COMPOSE_FILES:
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
    drop = set(audit.REQUIRED_SECRETS) | set(audit.REQUIRED_SETTINGS) | {"HELIX_HOLDOUT_UNLOCK"}
    return {
        k: v
        for k, v in environ.items()
        if not k.startswith(("COMPOSE_", "SANDBOX_")) and k not in drop
    }


def pinned_env(environ: Mapping[str, str], endpoint: str) -> dict[str, str]:
    env = {k: v for k, v in scrubbed_env(environ).items() if k not in DOCKER_OVERRIDES}
    env["DOCKER_HOST"] = endpoint
    return env


# ── Docker endpoint ──


def resolve_endpoint(environ: Mapping[str, str], runner: Runner) -> tuple[str, str]:
    """Resolve the one endpoint the docker CLI would use, then require it to be local.

    Docker's own precedence applies: DOCKER_HOST overrides any context; otherwise the
    effective context (DOCKER_CONTEXT, then the configured current context) decides. Only
    CLI-side `context` commands run here, never a daemon call.
    """
    host = environ.get("DOCKER_HOST", "")
    if host:
        endpoint, source = host, "DOCKER_HOST"
    else:
        name = runner(["docker", "context", "show"]).stdout.strip()
        inspect = runner(
            ["docker", "context", "inspect", name, "--format", "{{.Endpoints.docker.Host}}"]
        )
        endpoint, source = inspect.stdout.strip(), f"context {name}"
    if not endpoint:
        raise SandboxError("could not resolve a local docker endpoint")
    if not endpoint.startswith(LOCAL_SCHEMES):
        raise SandboxError(
            f"docker endpoint {endpoint!r} (from {source}) is not a local socket or pipe; "
            "refusing to run"
        )
    return endpoint, source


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


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def acquire(local: Path, owner_pid: int, endpoint: str) -> Run:
    """Take exclusive ownership of the sandbox, or raise without touching anything."""
    local.mkdir(parents=True, exist_ok=True)
    run_id, token = secrets.token_hex(6), secrets.token_hex(16)
    try:
        _write_private(
            _lock_path(local),
            json.dumps({"run_id": run_id, "owner_pid": owner_pid, "created": _now()}),
        )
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
        _write_private(run_dir / "sandbox.env", audit.render_env(env))
        _write_private(
            run_dir / "owner.json",
            json.dumps(
                {
                    "run_id": run_id,
                    "token": token,
                    "owner_pid": owner_pid,
                    "endpoint": endpoint,
                    "state": "active",
                    "created": _now(),
                }
            ),
        )
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)
        _lock_path(local).unlink(missing_ok=True)
        raise
    return Run(run_id, token, run_dir / "sandbox.env", endpoint)


def _owner(env_file: Path) -> dict[str, Any] | None:
    try:
        data: dict[str, Any] = json.loads((env_file.parent / "owner.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    return data


def pinned_endpoint(env_file: Path) -> str | None:
    owner = _owner(env_file)
    return str(owner["endpoint"]) if owner else None


def _ids(runner: Runner, kind: str, label: str) -> tuple[set[str], str]:
    base = {
        "ps": ["ps", "-a", "-q"],
        "volume": ["volume", "ls", "-q"],
        "network": ["network", "ls", "-q"],
    }
    proc = runner(["docker", *base[kind], "--filter", f"label={label}"])
    if proc.returncode != 0:
        return set(), f"cannot list {kind} resources for {label}"
    return set(proc.stdout.split()), ""


def cleanup_run(
    local: Path,
    run_id: str,
    runner: Runner,
    *,
    token: str | None = None,
    owner_dead: bool = False,
) -> list[str]:
    """Remove exactly this run's resources. Returns errors; an empty list means fully clean."""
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
    proven = (token is not None and hmac.compare_digest(token, str(owner["token"]))) or owner_dead
    if not proven:
        return [f"ownership of run {run_id} not proven (token mismatch or owner still alive)"]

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
    if errors:
        return errors + ["compose down was not run"]

    down = runner([*compose_args(env_file, project), "down", "-v", "--remove-orphans"])
    if down.returncode != 0:
        errors.append(f"compose down failed (exit {down.returncode}): {down.stderr.strip()[:200]}")
    for kind in ("ps", "volume", "network"):
        for label in (run_label, f"{PROJECT_LABEL}={project}"):
            left, err = _ids(runner, kind, label)
            if err:
                errors.append(err)
            if left:
                errors.append(f"leftover {kind} after cleanup: {', '.join(sorted(left))}")
    if errors:
        owner["state"] = "cleanup-failed"
        (run_dir / "owner.json").write_text(json.dumps(owner))
        return errors

    shutil.rmtree(run_dir)
    _lock_path(local).unlink(missing_ok=True)
    return []
