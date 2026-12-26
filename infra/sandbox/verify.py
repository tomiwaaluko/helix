#!/usr/bin/env python3
"""Helix SBX-02 local sandbox: ownership, compose wrapper, static audit, seed, live verifier.

Host side (needs only Python and the docker CLI):
  run-acquire  take exclusive ownership of the sandbox, pin one local Docker endpoint,
               and write this run's private env file
  run-status   print a field of the current lock (used by --down)
  run-cleanup  remove exactly this run's resources and surface any failure; --token for the
               owner, --recover only if this tool itself finds the owner process gone
  compose      run `docker compose` for a run: its project, the two files, its env file,
               the pinned endpoint
  static       render the compose config and audit it; needs no Docker daemon
  preflight    refuse to start unless the pinned daemon and the build context are safe
  host-ports   snapshot which loopback ports are open on the host
  host-audit   prove no container publishes a port and the host gained no listener
  redact       filter stdin, masking secret values, DSN credentials and bearer tokens

Container side (runs inside the sandbox network namespace through the verifier service):
  seed         apply the ClickHouse schema and the synthetic smoke seed
  live         run the verification phases against the edge, the app and the datastores
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shlex
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import audit
import canonical
import ignore
import packsql
import packtrust
import packverify
import runstate
import wire
from runstate import SandboxError

WEB_PORT, ORCH_HTTP_PORT, ORCH_GRPC_PORT = 3000, 8080, 50051
PROBE_PORTS = (5432, 8123, 9000, 4222, 8222, 6379, 9100, 9101, 6333, 6334, 8080, 50051, 3000)
PG_HOST = "postgres"
CH_URL, CH_USER = "http://clickhouse:8123", "helix"
NATS_HOST, NATS_PORT, NATS_MON = "nats", 4222, "http://nats:8222"
CA_PATH = "/etc/helix-ca/ca.pem"
SEED_DIR = "/sandbox/seed"
MIGRATIONS_DIR = "/migrations"
PG_TABLES = (
    "workflows",
    "runs",
    "tasks",
    "task_attempts",
    "checkpoints",
    "dead_letter_queue",
    "finetune_jobs",
    "embedding_jobs",
)
CH_TABLES = ("spans", "retrievals", "llm_calls", "eval_events")
RATE_BURST = 20
FLOAT_TOL = packverify.FLOAT64_TOL
PACE_SECONDS = 2.1
STATIC_PROJECT = "helix-sbx-static"
STACK_MARKERS = re.compile(
    r"(\bat\s+\S+\s+\(|node_modules|ECONNREFUSED|\.(ts|js|go):\d+|Error:|panic|goroutine)"
)


# ── output / evidence ──


@dataclass
class Recorder:
    secrets: list[str] = field(default_factory=list)
    out: Callable[[str], None] = print
    records: list[dict[str, Any]] = field(default_factory=list)

    def check(self, phase: str, name: str, ok: bool, detail: object = "") -> bool:
        text = " ".join(audit.redact(str(detail), self.secrets).split())
        self.out(f"{'PASS' if ok else 'FAIL'} {phase} {name}" + (f" {text}" if text else ""))
        self.records.append({"phase": phase, "check": name, "ok": ok, "detail": text})
        return ok

    @property
    def failures(self) -> int:
        return sum(1 for r in self.records if not r["ok"])

    def evidence(self, meta: dict[str, Any]) -> str:
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        body = {"timestamp": stamp, **meta, "checks": self.records}
        return "EVIDENCE " + json.dumps(body, sort_keys=True)

    def finish(self, label: str) -> int:
        passed = len(self.records) - self.failures
        self.out(f"{label}: {passed} passed, {self.failures} failed")
        return 1 if self.failures else 0


# ── docker and compose: one run, one project, one pinned endpoint ──


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def local_dir() -> Path:
    return repo_root() / "infra" / "sandbox" / ".local"


def host_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """CLI-side docker commands (context resolution) with the caller's own environment."""
    try:
        return subprocess.run(list(cmd), capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise SandboxError("docker CLI not found") from None


def pinned_runner(endpoint: str) -> runstate.Runner:
    def run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            list(cmd),
            cwd=repo_root(),
            env=runstate.pinned_env(os.environ, endpoint),
            capture_output=True,
            text=True,
            check=False,
        )

    return run


def env_file_errors(env_file: Path) -> list[str]:
    if not env_file.is_file():
        return [f"{env_file}: not found (it is created by `verify.py run-acquire`)"]
    env = audit.parse_env(env_file.read_text())
    errors = audit.validate_env(env) + audit.holdout_errors(os.environ)
    if env.get("SANDBOX_PACK_MODE") == "pack" and not env.get("SANDBOX_PACK_DIR"):
        errors.append("SANDBOX_PACK_MODE=pack without a staged SANDBOX_PACK_DIR")
    return errors


def project_of(env_file: Path, default: str | None = None) -> str:
    env = audit.parse_env(env_file.read_text()) if env_file.is_file() else {}
    run_id = env.get("SANDBOX_RUN_ID", "")
    if audit.RUN_ID_RE.match(run_id):
        return runstate.project_name(run_id)
    if default is not None:
        return default
    raise SandboxError(f"{env_file}: SANDBOX_RUN_ID missing or malformed")


def is_pack_run(env_file: Path) -> bool:
    if not env_file.is_file():
        return False
    return audit.parse_env(env_file.read_text()).get("SANDBOX_PACK_MODE") == "pack"


def local_images_enabled(env_file: Path) -> bool:
    """A run is local-images-only when its own env file says so (every pack run does)."""
    if not env_file.is_file():
        return False
    return audit.parse_env(env_file.read_text()).get("SANDBOX_LOCAL_IMAGES") == "1"


LOCAL_SERVICES = frozenset(audit.EXPECTED_SERVICES | {"tlsgen", "verifier", "canary"})
ONE_OFF_SERVICES = frozenset({"tlsgen", "verifier"})
# The only compose command shapes a local-images run may use: per subcommand, its flags (with
# how many values each takes), whether positionals are required, and which names they may be.
LOCAL_COMMANDS: dict[str, tuple[dict[str, int], str, frozenset[str] | None]] = {
    # `up` may name only the canary worker (the hourly timer adds it to a running stack).
    "up": (
        {"-d": 0, "--wait": 0, "--no-build": 0, "--pull": 1, "--wait-timeout": 1, "--no-deps": 0},
        "optional-services",
        frozenset({"canary"}),
    ),
    "run": ({"--rm": 0, "-T": 0, "--no-deps": 0}, "service+command", ONE_OFF_SERVICES),
    "exec": ({"-T": 0}, "service+command", LOCAL_SERVICES),
    "stop": ({}, "services", LOCAL_SERVICES),
    "logs": ({"--no-color": 0, "--tail": 1}, "optional-services", LOCAL_SERVICES),
    "ps": ({"-a": 0, "--format": 1}, "none", None),
    "config": ({"--format": 1, "--quiet": 0, "-q": 0}, "none", None),
    "version": ({"--short": 0}, "none", None),
}


def parse_local_args(args: Sequence[str]) -> tuple[str, dict[str, list[str]], list[str]]:
    """Parse one compose call against LOCAL_COMMANDS, or refuse it.

    Only `--profile VALUE` may precede the subcommand. Flags come first, each at most once and
    only if known; a service name (and, for `run` and `exec`, the command after it) follows.
    """
    toks, i = list(args), 0
    while i < len(toks) and toks[i].startswith("-"):
        if toks[i] != "--profile" or i + 1 >= len(toks):
            raise SandboxError(f"compose option {toks[i]!r} is not allowed in a local-images run")
        i += 2
    if i >= len(toks):
        raise SandboxError("no compose subcommand given")
    sub, rest = toks[i], toks[i + 1 :]
    if sub not in LOCAL_COMMANDS:
        raise SandboxError(f"compose {sub} is not a supported local-images command")
    flag_arity, positionals, names = LOCAL_COMMANDS[sub]
    seen: dict[str, list[str]] = {}
    j = 0
    while j < len(rest) and rest[j].startswith("-"):
        flag = rest[j]
        if flag not in flag_arity or flag in seen:
            raise SandboxError(f"compose {sub}: option {flag!r} is unknown or repeated")
        values = rest[j + 1 : j + 1 + flag_arity[flag]]
        if len(values) != flag_arity[flag]:
            raise SandboxError(f"compose {sub}: option {flag!r} needs a value")
        seen[flag] = values
        j += 1 + flag_arity[flag]
    tail = rest[j:]
    if positionals == "none" and tail:
        raise SandboxError(f"compose {sub} takes no further arguments here: {tail[0]!r}")
    if positionals in ("service+command", "services") and not tail:
        raise SandboxError(f"compose {sub} needs a service")
    if names is not None and tail:
        listed = tail[:1] if positionals == "service+command" else tail
        if any(n not in names for n in listed):
            raise SandboxError(f"compose {sub}: service {listed[0]!r} is not allowed")
    return sub, seen, tail


def check_local_images_args(args: Sequence[str]) -> None:
    """In a local-images run only the supported shapes pass, and every image-starting call
    (`up`, `run`) is unambiguous about not pulling and not building."""
    sub, flags, tail = parse_local_args(args)
    if sub == "up":
        if "--no-build" not in flags or flags.get("--pull") != ["never"]:
            raise SandboxError("compose up needs --no-build --pull never in a local-images run")
        timeout = flags.get("--wait-timeout")
        if timeout is not None and not timeout[0].isdigit():
            raise SandboxError("compose up: --wait-timeout needs a number of seconds")
    elif sub == "run" and tail[0] not in ONE_OFF_SERVICES:
        raise SandboxError(f"compose run may only start {sorted(ONE_OFF_SERVICES)}")


def is_seed_call(args: Sequence[str]) -> bool:
    """The one call that authorises a restore: `run ... verifier seed`."""
    sub, _, tail = parse_local_args(args)
    return sub == "run" and tail[:2] == ["verifier", "seed"]


def claim_seed(env_file: Path) -> None:
    """Claim this run's single seed, before it starts and for good, even if it then fails."""
    run_dir = runstate.bind_run_dir(local_dir(), env_file)
    try:
        fd = os.open(run_dir / "seed-attempted", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise SandboxError(
            "a seed was already attempted for this run; there is no retry, start a fresh run"
        ) from None
    os.close(fd)


def effective_local_images_errors(env_file: Path, project: str) -> list[str]:
    """What compose would really do: render the run's whole config and demand pull_policy never
    and no build section on every service, before an image-starting call is made."""
    proc = subprocess.run(
        [
            *runstate.compose_args(env_file, project, local_images=True),
            "--profile",
            "*",
            "config",
            "--format",
            "json",
        ],
        cwd=repo_root(),
        env=runstate.scrubbed_env(os.environ),
        capture_output=True,
        text=True,
        check=False,
    )
    failed = f"compose could not render the effective configuration (exit {proc.returncode})"
    if proc.returncode != 0:
        return [failed]
    try:
        cfg = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return [failed]
    return audit.audit_local_images(cfg, audit.ALL_SERVICES)


def run_compose(
    env_file: Path,
    args: Sequence[str],
    *,
    validate: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run docker compose for one run. Daemon-touching commands need the run's pinned endpoint."""
    if validate:
        errors = env_file_errors(env_file)
        if errors:
            raise SandboxError("; ".join(errors))
    needs_daemon = runstate.compose_subcommand(args) not in ("config", "version")
    if needs_daemon:
        endpoint = runstate.pinned_endpoint(env_file)
        if endpoint is None:
            raise SandboxError(
                f"{env_file}: no ownership record; compose only runs for an acquired run"
            )
        env = runstate.pinned_env(os.environ, endpoint)
    else:
        env = runstate.scrubbed_env(os.environ)
    project = project_of(env_file, None if validate else STATIC_PROJECT)
    local = local_images_enabled(env_file)
    if local:
        check_local_images_args(args)
        # The canary worker writes a workers row when it starts; a restored pack stays as restored.
        if is_pack_run(env_file) and runstate.compose_subcommand(args) == "up" and "canary" in args:
            raise SandboxError("a pack run never starts the canary worker")
        if is_pack_run(env_file) and is_seed_call(args):
            claim_seed(env_file)
        if runstate.compose_subcommand(args) in ("up", "run"):
            problems = effective_local_images_errors(env_file, project)
            if problems:
                raise SandboxError(
                    "effective compose config would pull or build: " + "; ".join(problems[:3])
                )
    return subprocess.run(
        runstate.compose_args(env_file, project, local_images=local) + list(args),
        cwd=repo_root(),
        env=env,
        capture_output=capture,
        text=True,
        check=False,
    )


def secret_values(env: dict[str, str]) -> list[str]:
    return [env[n] for n in audit.REQUIRED_SECRETS if env.get(n)]


def cmd_redact(env_file: Path | None) -> int:
    secrets: list[str] = []
    if env_file is not None and env_file.is_file():
        secrets = secret_values(audit.parse_env(env_file.read_text()))
    for line in sys.stdin:
        sys.stdout.write(audit.redact(line, secrets))
    return 0


# ── run ownership commands ──


def check_pid_kind(pid_kind: str, platform: str) -> None:
    """The shell must say what kind of pid it is passing, and it must fit this OS."""
    if pid_kind not in ("winpid", "native"):
        raise SandboxError(f"unknown pid kind {pid_kind!r}; expected winpid or native")
    if platform == "win32" and pid_kind != "winpid":
        raise SandboxError(
            "on Windows the owner pid must be the Windows pid mapped through "
            "/proc/$$/winpid (kind winpid), not the shell's MSYS pid; refusing"
        )
    if platform != "win32" and pid_kind == "winpid":
        raise SandboxError("pid kind winpid is only valid on Windows; refusing")


def pack_preparer(pack: str, commit: str) -> runstate.Prepare:
    """Stage the pack from the reviewed commit into the run directory, then name it in the env."""

    def prepare(run_dir: Path, run_id: str) -> dict[str, str]:
        try:
            staged = packtrust.stage_pack(repo_root(), pack, commit, run_dir / "pack")
        except (packtrust.TrustError, OSError) as e:
            raise SandboxError(f"pack {pack!r} is not trusted: {e}") from None
        return {
            "SANDBOX_PACK_DIR": audit.PACK_DIR_FMT.format(run_id=run_id),
            "SANDBOX_PACK_MODE": "pack",
            "SANDBOX_PACK_DIGEST": staged.digest,
            "SANDBOX_PACK_COMMIT": staged.commit,
            "SANDBOX_LOCAL_IMAGES": "1",
        }

    return prepare


def cmd_run_acquire(
    owner_pid: int,
    shell: bool,
    pid_kind: str,
    platform: str = sys.platform,
    *,
    pack: str | None = None,
    pack_commit: str | None = None,
    local_images: bool = False,
) -> int:
    errors = audit.holdout_errors(os.environ)
    if errors:
        raise SandboxError("; ".join(errors))
    check_pid_kind(pid_kind, platform)
    if (pack is None) != (pack_commit is None):
        raise SandboxError("--pack and --pack-commit go together (the reviewed commit to trust)")
    endpoint, source = runstate.resolve_endpoint(os.environ, host_runner)
    run = runstate.acquire(
        local_dir(),
        owner_pid,
        endpoint,
        prepare=pack_preparer(pack, pack_commit) if pack and pack_commit else None,
        local_images=local_images or pack is not None,
    )
    if shell:
        print(f"RUN_ID={shlex.quote(run.run_id)}")
        print(f"ENV_FILE={shlex.quote(run.env_file.as_posix())}")
        print(f"RUN_TOKEN={shlex.quote(run.token)}")
    print(f"acquired run {run.run_id} on {endpoint} ({source})", file=sys.stderr)
    return 0


def cmd_run_status(field_name: str) -> int:
    lock = runstate.read_lock(local_dir())
    if lock is not None:
        print(lock.get(field_name, ""))
    return 0


def _no_docker(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    raise SandboxError("no pinned docker endpoint for this run; refusing to call docker")


def cmd_run_cleanup(run_id: str, token: str | None, recover: bool) -> int:
    local = local_dir()
    endpoint = runstate.pinned_endpoint(local / "runs" / run_id / "sandbox.env")
    runner = pinned_runner(endpoint) if endpoint else _no_docker
    errors = runstate.cleanup_run(local, run_id, runner, token=token, recover=recover)
    for e in errors:
        print(f"CLEANUP FAILED: {e}", file=sys.stderr)
    if not errors:
        print(f"cleanup complete for run {run_id}")
    return 1 if errors else 0


# ── fresh target, fresh volumes and local images (host side, pack and local-images runs) ──

DECLARED_VOLUMES = (
    "tls_edge",
    "tls_ca",
    "qdrant_storage",
    "postgres_data",
    "nats_data",
    "clickhouse_data",
    "minio_data",
)
DATA_VOLUMES = ("postgres_data", "clickhouse_data", "nats_data")


def fresh_target_errors(runner: runstate.Runner, run_id: str) -> list[str]:
    """Before the first compose call: nothing of this run's project exists yet.

    Containers are named `<project>-<service>-<n>` (hyphens), volumes and networks
    `<project>_<name>` (underscore), so each kind is matched by its own prefix, and by its
    labels, and a container mounting any of the project's volumes counts too.
    """
    project = runstate.project_name(run_id)
    errors: list[str] = []
    labels = (f"{runstate.RUN_LABEL}={run_id}", f"{runstate.PROJECT_LABEL}={project}")
    for kind in ("ps", "volume", "network"):
        for label in labels:
            found, err = runstate._ids(runner, kind, label)
            if err:
                errors.append(err)
            if found:
                errors.append(f"{kind} resources already carry {label}: {', '.join(sorted(found))}")
    for kind in ("volume", "network"):
        named, err = runstate._named(runner, kind, project)
        if err:
            errors.append(err)
        if named:
            errors.append(f"{kind} already named {project}_*: {', '.join(sorted(named))}")
    proc = runner(["docker", "ps", "-a", "--filter", f"name={project}-", "--format", "{{.Names}}"])
    if proc.returncode != 0:
        errors.append(f"cannot list containers named {project}-*")
    named_containers = [n for n in proc.stdout.split() if n.startswith(f"{project}-")]
    if named_containers:
        errors.append(
            f"containers already named {project}-*: {', '.join(sorted(named_containers))}"
        )
    for vol in DECLARED_VOLUMES:
        mounting = runner(["docker", "ps", "-a", "-q", "--filter", f"volume={project}_{vol}"])
        if mounting.returncode != 0:
            errors.append(f"cannot list containers mounting {project}_{vol}")
        elif mounting.stdout.strip():
            errors.append(f"a container already mounts {project}_{vol}")
    return errors


def fresh_volumes_errors(runner: runstate.Runner, run_id: str, acquired_at: datetime) -> list[str]:
    """After `up`, before the seed: the data volumes are this run's, labelled twice, and new."""
    project = runstate.project_name(run_id)
    wanted = [f"{project}_{v}" for v in DATA_VOLUMES]
    listed = runner(["docker", "volume", "inspect", *wanted])
    if listed.returncode != 0:
        return [f"cannot inspect the data volumes {', '.join(wanted)}"]
    try:
        volumes = json.loads(listed.stdout)
    except json.JSONDecodeError:
        return ["docker volume inspect did not return JSON"]
    errors: list[str] = []
    by_name = {v.get("Name"): v for v in volumes}
    for name in wanted:
        vol = by_name.get(name)
        if vol is None:
            errors.append(f"volume {name} does not exist")
            continue
        labels = vol.get("Labels") or {}
        if (
            labels.get(runstate.RUN_LABEL) != run_id
            or labels.get(runstate.PROJECT_LABEL) != project
        ):
            errors.append(f"volume {name} lacks this run's two ownership labels")
        try:
            created = packverify.parse_db_ts(vol.get("CreatedAt", ""))
        except (TypeError, ValueError):
            errors.append(f"volume {name} has no readable CreatedAt")
            continue
        if created < acquired_at:
            errors.append(f"volume {name} was created before this run took the sandbox")
    named, err = runstate._named(runner, "volume", project)
    if err:
        errors.append(err)
    stray = sorted(n for n in named if n.removeprefix(f"{project}_") not in DECLARED_VOLUMES)
    if stray:
        errors.append(f"unexpected volumes in the project: {', '.join(stray)}")
    return errors


def cmd_fresh_target(env_file: Path) -> int:
    env = audit.parse_env(env_file.read_text())
    endpoint = runstate.pinned_endpoint(env_file)
    if endpoint is None:
        raise SandboxError(f"{env_file}: no ownership record")
    rec = Recorder(secrets=secret_values(env))
    errors = fresh_target_errors(pinned_runner(endpoint), env["SANDBOX_RUN_ID"])
    rec.check(
        "fresh-target",
        "no container, volume or network of this run exists yet",
        not errors,
        "; ".join(errors[:4]),
    )
    return rec.finish("fresh-target")


def cmd_fresh_volumes(env_file: Path) -> int:
    env = audit.parse_env(env_file.read_text())
    endpoint = runstate.pinned_endpoint(env_file)
    lock = runstate.read_lock(local_dir())
    if endpoint is None or lock is None or lock.get("run_id") != env["SANDBOX_RUN_ID"]:
        raise SandboxError(f"{env_file}: this run does not hold the sandbox lock")
    acquired = packverify.parse_db_ts(str(lock.get("created", "")))
    rec = Recorder(secrets=secret_values(env))
    errors = fresh_volumes_errors(pinned_runner(endpoint), env["SANDBOX_RUN_ID"], acquired)
    rec.check(
        "fresh-volumes",
        "data volumes are this run's, doubly labelled, created after the lock",
        not errors,
        "; ".join(errors[:4]),
    )
    return rec.finish("fresh-volumes")


def service_images(cfg: dict[str, Any]) -> dict[str, str]:
    return {
        name: str(svc["image"]) for name, svc in sorted(cfg["services"].items()) if svc.get("image")
    }


def image_check_errors(
    cfg: dict[str, Any],
    runner: runstate.Runner,
    expected: Iterable[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Every image the run will start must already be present locally; nothing may build or pull."""
    errors = audit.audit_local_images(cfg, expected)
    ids: dict[str, str] = {}
    if not isinstance(cfg.get("services"), dict):
        return errors, ids
    for image in sorted(set(service_images(cfg).values())):
        proc = runner(["docker", "image", "inspect", "--format", "{{.Id}}", image])
        if proc.returncode != 0 or not proc.stdout.strip():
            errors.append(f"image {image} is not present locally (this run never pulls or builds)")
        else:
            ids[image] = proc.stdout.strip()
    return errors, ids


def cmd_image_check(env_file: Path) -> int:
    env = audit.parse_env(env_file.read_text())
    endpoint = runstate.pinned_endpoint(env_file)
    if endpoint is None:
        raise SandboxError(f"{env_file}: no ownership record")
    rec = Recorder(secrets=secret_values(env))
    proc = run_compose(
        env_file,
        ["--profile", "tools", "--profile", "verify", "config", "--format", "json"],
        capture=True,
    )
    if proc.returncode != 0:
        rec.check(
            "image-check",
            "compose renders the run's configuration",
            False,
            proc.stderr.strip()[:200],
        )
        return rec.finish("image-check")
    errors, ids = image_check_errors(
        json.loads(proc.stdout), pinned_runner(endpoint), audit.IMAGE_CHECK_SERVICES
    )
    rec.check(
        "image-check",
        "every image is local; no build and no pull is possible",
        not errors,
        "; ".join(errors[:4]),
    )
    for image, image_id in ids.items():
        rec.out(f"IMAGE {image} {image_id}")
    return rec.finish("image-check")


# ── static tier ──


def render(env_file: Path, *extra: str) -> tuple[dict[str, Any] | None, str]:
    proc = run_compose(
        env_file, [*extra, "config", "--format", "json"], validate=False, capture=True
    )
    if proc.returncode != 0:
        return None, proc.stderr
    parsed: dict[str, Any] = json.loads(proc.stdout)
    return parsed, ""


def check_compose_version(rec: Recorder, phase: str) -> bool:
    try:
        version = subprocess.run(
            ["docker", "compose", "version", "--short"],
            capture_output=True,
            text=True,
            check=False,
            env=runstate.scrubbed_env(os.environ),
        )
    except FileNotFoundError:
        return rec.check(phase, "docker CLI present", False, "install the docker CLI (compose v2)")
    ok = version.returncode == 0 and runstate.compose_meets_minimum(version.stdout)
    return rec.check(
        phase, "compose >= 2.24.4 (!reset/!override)", ok, version.stdout.strip() or "not found"
    )


def committed_pack_errors(pack: Path) -> list[str]:
    sizes, errors = packtrust.check_entries(pack)
    if errors:
        return errors
    try:
        files = {n: packtrust.read_nofollow(pack / n, s) for n, s in sizes.items()}
    except (OSError, packtrust.TrustError) as e:
        return [str(e)]
    return packtrust.validate_files(files)


def cmd_static(env_file: Path | None) -> int:
    rec = Recorder()
    phase = "static"
    root = repo_root()
    here = Path(__file__).parent
    if not check_compose_version(rec, phase):
        return rec.finish("static")

    with tempfile.TemporaryDirectory() as tmp:
        if env_file is None:
            path = Path(tmp) / "sandbox.env"
            env = audit.generate_env()
            path.write_text(audit.render_env(env))
        else:
            path, env = env_file, audit.parse_env(env_file.read_text())
        rec.secrets = secret_values(env)
        errors = audit.validate_env(env)
        rec.check(
            phase,
            "env inputs valid (no defaults, placeholders or weak secrets)",
            not errors,
            "; ".join(errors),
        )
        if errors:
            return rec.finish("static")

        default_cfg, err1 = render(path)
        all_cfg, err2 = render(path, "--profile", "*")
        if not rec.check(
            phase,
            "compose renders with the sandbox env",
            bool(default_cfg and all_cfg),
            err1 or err2,
        ):
            return rec.finish("static")
        assert default_cfg is not None and all_cfg is not None
        for label, errs in (
            (
                "service set is exactly the required stack, images pinned",
                audit.audit_services(default_cfg),
            ),
            (
                "no published ports, shared namespace, internal datastore network",
                audit.audit_publications(all_cfg),
            ),
            (
                "every service, network and volume carries the run ownership label",
                audit.audit_run_labels(all_cfg, env["SANDBOX_RUN_ID"]),
            ),
            (
                "no dev defaults or placeholders in the rendered config",
                audit.find_dev_defaults(default_cfg),
            ),
            ("required secrets reach the services", audit.audit_secret_wiring(default_cfg, env)),
        ):
            rec.check(phase, label, not errs, "; ".join(errs))
        local_path = Path(tmp) / "local.env"
        local_path.write_text(audit.render_env({**env, "SANDBOX_LOCAL_IMAGES": "1"}))
        local_cfg, err3 = render(local_path, "--profile", "*")
        errs = audit.audit_local_images(local_cfg, audit.ALL_SERVICES) if local_cfg else [err3]
        rec.check(
            phase,
            "local-images overlay: every service pull_policy never, no build",
            not errs,
            "; ".join(errs[:3]),
        )
        svc = default_cfg["services"]
        rec.check(
            phase,
            "postgres readiness uses TCP after bootstrap",
            "pg_isready -h 127.0.0.1 " in svc["postgres"]["healthcheck"]["test"][-1],
        )
        rec.check(
            phase,
            "edge and orchestrator bind loopback",
            (
                svc["edge"]["environment"].get("SANDBOX_EDGE_LISTEN") == "127.0.0.1"
                and svc["orchestrator"]["environment"].get("BIND_ADDR") == "127.0.0.1"
            ),
        )
        rec.check(
            phase,
            "orchestrator metrics listener is off",
            svc["orchestrator"]["environment"].get("HELIX_METRICS_ADDR") == "off",
        )
        rec.check(
            phase,
            "orchestrator Postgres retention is off",
            svc["orchestrator"]["environment"].get("HELIX_RETENTION_ENABLED") == "false",
        )
        rec.check(
            phase,
            "dashboard trusts only the sandbox name",
            (svc["web"]["environment"].get("HELIX_TRUSTED_HOSTS") == env["SANDBOX_SERVER_NAME"]),
        )
        rec.check(
            phase,
            "verifier and tlsgen join only via profiles, no ports",
            ("verifier" in all_cfg["services"] and "tlsgen" in all_cfg["services"]),
        )

        for name in (*audit.REQUIRED_SECRETS, *audit.REQUIRED_SETTINGS):
            for label, mutate in (("missing", None), ("empty", "")):
                if label == "empty" and name not in audit.REQUIRED_SECRETS:
                    continue
                broken = {k: v for k, v in env.items() if k != name}
                if mutate is not None:
                    broken[name] = mutate
                bad = Path(tmp) / f"broken-{name}-{label}.env"
                bad.write_text("".join(f"{k}={v}\n" for k, v in broken.items()))
                proc = run_compose(bad, ["config", "--quiet"], validate=False, capture=True)
                rec.check(
                    phase,
                    f"render fails closed with {name} {label}",
                    proc.returncode != 0 and name in proc.stderr,
                )

    errs = audit.audit_template((here / "edge" / "default.conf.template").read_text())
    rec.check(phase, "edge template directives", not errs, "; ".join(errs))
    errs = audit.scan_pack(here / "seed")
    rec.check(phase, "seed pack is synthetic and valid", not errs, "; ".join(errs))
    packs = sorted(p for p in (here / "packs").glob("*") if p.is_dir())
    pack_errs = [f"{p.name}: {e}" for p in packs for e in committed_pack_errors(p)]
    rec.check(
        phase,
        f"{len(packs)} committed demo pack(s) pass the trust validators "
        "(allowlist, caps, manifest, SQL)",
        not pack_errs,
        "; ".join(pack_errs[:3]),
    )
    scripts = {
        "rehearse.sh": (here / "rehearse.sh").read_text(),
        "Makefile": (root / "Makefile").read_text(),
    }
    errs = audit.audit_scripts(scripts)
    rec.check(phase, "scripts use only the owned-run wrapper", not errs, "; ".join(errs))
    errs = ignore.context_leaks(root, here / "Dockerfile.dockerignore")
    rec.check(
        phase,
        "no untracked file would enter the image build context",
        not errs,
        "; ".join(errs[:5]),
    )
    gitignore = (here / ".gitignore").read_text().split()
    rec.check(phase, "env and evidence directory are gitignored", ".local/" in gitignore)
    return rec.finish("static")


# ── host-side live helpers ──


def preflight_checks(env_file: Path) -> Recorder:
    rec = Recorder()
    phase = "preflight"
    errors = env_file_errors(env_file)
    rec.check(phase, "env file valid, no holdout unlock", not errors, "; ".join(errors))
    if errors:
        return rec
    env = audit.parse_env(env_file.read_text())
    rec.secrets = secret_values(env)
    endpoint = runstate.pinned_endpoint(env_file)
    try:
        local = bool(endpoint) and bool(runstate.validate_endpoint(endpoint or ""))
        why = endpoint or "none"
    except SandboxError as e:
        local, why = False, str(e)
    rec.check(phase, "run is pinned to one local docker endpoint", local, why)
    if not local or endpoint is None:
        return rec
    check_compose_version(rec, phase)
    errs = ignore.context_leaks(repo_root(), Path(__file__).parent / "Dockerfile.dockerignore")
    rec.check(
        phase,
        "no untracked file would enter the image build context",
        not errs,
        "; ".join(errs[:5]),
    )
    run = pinned_runner(endpoint)
    info = run(["docker", "info", "--format", "{{.OSType}}"])
    rec.check(
        phase,
        "docker daemon running Linux containers",
        info.stdout.strip() == "linux",
        info.stdout.strip() or info.stderr.strip(),
    )
    label = f"label={audit.RUN_LABEL}={env['SANDBOX_RUN_ID']}"
    for kind, cmd in (
        ("containers", ["ps", "-a", "-q"]),
        ("volumes", ["volume", "ls", "-q"]),
        ("networks", ["network", "ls", "-q"]),
    ):
        proc = run(["docker", *cmd, "--filter", label])
        rec.check(
            phase,
            f"no pre-existing {kind} for this run id",
            proc.returncode == 0 and not proc.stdout.strip(),
        )
    return rec


def open_host_ports(ports: Sequence[int]) -> list[str]:
    found: list[str] = []
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        for port in ports:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                try:
                    if s.connect_ex((addr, port)) == 0:
                        found.append(f"{addr}:{port}")
                except OSError:
                    continue
    return found


def host_probe_ports(env: dict[str, str]) -> list[int]:
    extra = [int(env["SANDBOX_HTTPS_PORT"]), int(env["SANDBOX_HTTP_PORT"])]
    return sorted(set(PROBE_PORTS) | set(extra))


def parse_compose_ps(text: str) -> list[dict[str, Any]]:
    text = text.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        return data if isinstance(data, list) else [data]
    except json.JSONDecodeError:
        return [json.loads(line) for line in text.splitlines() if line.strip()]


def cmd_host_ports(env_file: Path, out: Path) -> int:
    env = audit.parse_env(env_file.read_text())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(open_host_ports(host_probe_ports(env))))
    print(f"recorded host loopback ports to {out}")
    return 0


def cmd_host_audit(env_file: Path, baseline: Path) -> int:
    rec = Recorder()
    phase = "host-audit"
    env = audit.parse_env(env_file.read_text())
    rec.secrets = secret_values(env)
    endpoint = runstate.pinned_endpoint(env_file)
    if endpoint is None:
        raise SandboxError(f"{env_file}: no ownership record")
    run = pinned_runner(endpoint)
    ps = run_compose(env_file, ["ps", "-a", "--format", "json"], capture=True)
    rows = parse_compose_ps(ps.stdout) if ps.returncode == 0 else []
    names = {r.get("Service") for r in rows}
    rec.check(
        phase,
        "all stack services present",
        audit.EXPECTED_SERVICES <= names,
        sorted(audit.EXPECTED_SERVICES - names),
    )
    rec.check(
        phase,
        "all stack services running",
        all(
            r.get("State") == "running" for r in rows if r.get("Service") in audit.EXPECTED_SERVICES
        ),
    )
    published = [
        r["Service"] for r in rows if any(p.get("PublishedPort") for p in r.get("Publishers") or [])
    ]
    rec.check(phase, "compose ps shows no publishers", not published, published)
    ids = [r["ID"] for r in rows]
    inspect = run(["docker", "inspect", *ids]) if ids else None
    containers = json.loads(inspect.stdout) if inspect and inspect.returncode == 0 else []
    bound = [
        c["Name"]
        for c in containers
        if c["HostConfig"].get("PortBindings")
        or any(v for v in (c["NetworkSettings"].get("Ports") or {}).values())
    ]
    rec.check(
        phase, "docker inspect shows no host port bindings", bool(containers) and not bound, bound
    )
    unlabeled = [
        c["Name"]
        for c in containers
        if c["Config"]["Labels"].get(audit.RUN_LABEL) != env["SANDBOX_RUN_ID"]
    ]
    rec.check(phase, "every container carries this run's ownership label", not unlabeled, unlabeled)
    bad_mode = [
        c["Name"]
        for c in containers
        if c["Config"]["Labels"].get("com.docker.compose.service") in audit.SHARED_NS_SERVICES
        and not str(c["HostConfig"]["NetworkMode"]).startswith("container:")
    ]
    rec.check(phase, "app and edge containers share the ns namespace", not bad_mode, bad_mode)
    privileged = [
        c["Name"]
        for c in containers
        if c["HostConfig"].get("Privileged") or c["HostConfig"]["NetworkMode"] == "host"
    ]
    rec.check(phase, "no privileged or host-network container", not privileged, privileged)
    project = runstate.project_name(env["SANDBOX_RUN_ID"])
    net = run(
        [
            "docker",
            "network",
            "inspect",
            f"{project}_datastores",
            "--format",
            "{{.Internal}} {{.Driver}}",
        ]
    )
    rec.check(
        phase,
        "datastores network is an internal bridge",
        net.stdout.split() == ["true", "bridge"],
        net.stdout.strip() or net.stderr.strip(),
    )
    before = set(json.loads(baseline.read_text()))
    after = set(open_host_ports(host_probe_ports(env)))
    rec.check(
        phase,
        "host loopback listeners unchanged by the stack",
        before == after,
        f"new={sorted(after - before)}",
    )
    return rec.finish("host-audit")


# ── in-namespace configuration ──


@dataclass(frozen=True)
class LiveConfig:
    name: str
    https_port: int
    http_port: int
    listen: str
    pg_password: str
    ch_password: str
    nats_token: str
    api_token: str

    @classmethod
    def from_env(cls, environ: dict[str, str] | os._Environ[str]) -> LiveConfig:
        env = dict(environ)
        errors = audit.validate_env(env) + audit.holdout_errors(env)
        if errors:
            raise SandboxError("; ".join(errors))
        return cls(
            env["SANDBOX_SERVER_NAME"],
            int(env["SANDBOX_HTTPS_PORT"]),
            int(env["SANDBOX_HTTP_PORT"]),
            env["SANDBOX_EDGE_LISTEN"],
            env["HELIX_PG_PASSWORD"],
            env["HELIX_CH_PASSWORD"],
            env["HELIX_NATS_TOKEN"],
            env["HELIX_API_TOKEN"],
        )

    @property
    def secrets(self) -> list[str]:
        return [self.pg_password, self.ch_password, self.nats_token, self.api_token]

    @property
    def authority(self) -> str:
        return f"{self.name}:{self.https_port}"

    @property
    def origin(self) -> str:
        return f"https://{self.authority}"

    def pg_rows(self, sql: str, password: str | None = None) -> list[list[str]]:
        pw = self.pg_password if password is None else password
        return wire.psql_rows(pw, sql, host=PG_HOST)

    def pg_json(self, sql: str) -> Any:
        return wire.psql_json(self.pg_password, sql, host=PG_HOST)

    def pg_file(self, path: Path) -> None:
        proc = wire.psql_run(self.pg_password, file=str(path), host=PG_HOST)
        if proc.returncode != 0:
            raise wire.PgError(
                proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "psql failed"
            )

    def ch(
        self,
        sql: str,
        *,
        user: str = CH_USER,
        password: str | None = None,
        fmt: str | None = "JSON",
    ) -> dict[str, Any]:
        pw = self.ch_password if password is None else password
        return wire.ch_query(CH_URL, user, pw, sql, fmt=fmt)


def retry[T](fn: Callable[[], T], timeout: float = 90.0, interval: float = 2.0) -> T:
    deadline = time.monotonic() + timeout
    while True:
        try:
            return fn()
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(interval)


# ── seed ──


def latest_migration(migrations: Path) -> int:
    return max(int(p.name.split("_", 1)[0]) for p in migrations.glob("*.up.sql"))


PARTIAL_EXIT = 6
PARTIAL_MESSAGE = "partial restore: target spent; run cleanup and start a fresh run"


def read_manifest(seed_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((seed_dir / "manifest.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def run_mode(environ: Mapping[str, str]) -> tuple[str, str]:
    """The run's own mode and pack digest, from the env the host wrote: never from the mount.

    A pack run is `pack` with a digest; anything else is an explicit (or defaulted) smoke run
    with no digest. Any other combination is refused, so a pack run can never end up on the
    smoke path (or report the pack phase as n/a) because of what its manifest says.
    """
    mode = environ.get("SANDBOX_PACK_MODE", "") or "smoke"
    digest = environ.get("SANDBOX_PACK_DIGEST", "")
    if mode not in ("smoke", "pack"):
        raise SandboxError(f"SANDBOX_PACK_MODE {mode!r} is neither smoke nor pack")
    if mode == "pack" and not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise SandboxError("a pack run needs SANDBOX_PACK_DIGEST (64 hex); refusing to guess")
    if mode == "smoke" and digest:
        raise SandboxError("SANDBOX_PACK_DIGEST is set in a smoke run; refusing")
    return mode, digest


def cmd_seed(seed_dir: Path, migrations: Path) -> int:
    mode, digest = run_mode(os.environ)
    cfg = LiveConfig.from_env(os.environ)
    rec = Recorder(secrets=cfg.secrets)
    if mode == "pack":
        return seed_pack(cfg, rec, seed_dir, migrations, digest)
    if "pack_format" in read_manifest(seed_dir):
        rec.check("seed", "a smoke run is not given a demo pack", False, "mount holds a pack")
        return rec.finish("seed")
    return seed_smoke(cfg, rec, seed_dir, migrations)


def seed_smoke(cfg: LiveConfig, rec: Recorder, seed_dir: Path, migrations: Path) -> int:
    phase = "seed"
    errs = audit.scan_pack(seed_dir)
    if not rec.check(phase, "seed pack is synthetic and valid", not errs, "; ".join(errs)):
        return rec.finish("seed")

    retry(lambda: cfg.ch("SELECT 1"))
    want = latest_migration(migrations)

    def migrated() -> None:
        row = cfg.pg_rows("SELECT max(version), bool_and(NOT dirty) FROM schema_migrations")[0]
        if not row[0] or int(row[0]) < want or row[1] != "t":
            raise RuntimeError("postgres migrations not applied yet")

    retry(migrated)
    rec.check(phase, "postgres migrations applied by the orchestrator", True, f"version>={want}")

    count = 0
    for schema in sorted((migrations / "clickhouse").glob("*.sql")):
        for stmt in wire.split_statements(schema.read_text()):
            cfg.ch(stmt, fmt=None)
            count += 1
    rec.check(phase, "clickhouse schema applied (idempotent)", True, f"{count} statements")
    problems = ch_retention_problems(cfg, enabled=True)
    if not rec.check(phase, "clickhouse telemetry expires at 90 days", not problems, problems):
        return rec.finish("seed")

    for stmt in wire.split_statements((seed_dir / "clickhouse.sql").read_text()):
        cfg.ch(stmt, fmt=None)
    cfg.pg_file(seed_dir / "postgres.sql")
    rec.check(phase, "synthetic smoke seed applied", True)
    return rec.finish("seed")


class Store(Protocol):
    """What the restore needs from the two datastores (LiveConfig, or a fake in tests)."""

    def pg_rows(self, sql: str, password: str | None = None) -> list[list[str]]: ...

    def pg_json(self, sql: str) -> Any: ...

    def pg_file(self, path: Path) -> None: ...

    def ch(
        self, sql: str, *, user: str = ..., password: str | None = ..., fmt: str | None = ...
    ) -> dict[str, Any]: ...


def gate_facts(store: Store, latest: int) -> list[str]:
    """Everything that must be true of a target before the one and only write."""
    errors: list[str] = []
    rows = store.pg_rows(
        "SELECT version::text, CASE WHEN dirty THEN 't' ELSE 'f' END FROM schema_migrations"
    )
    errors += packverify.migration_problems(rows, latest)
    tables = [
        r[0]
        for r in store.pg_rows(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' "
            "AND table_type = 'BASE TABLE' AND table_name <> 'schema_migrations' ORDER BY 1"
        )
    ]
    counts: dict[str, int] = {}
    known = [t for t in tables if t in canonical.PG_APP_TABLES]
    if known:
        union = " UNION ALL ".join(f"SELECT '{t}', count(*)::text FROM {t}" for t in known)
        counts = {name: int(n) for name, n in store.pg_rows(union)}
    errors += packverify.pg_table_problems(tables, counts)
    names = [
        r["name"]
        for r in store.ch("SELECT name FROM system.tables WHERE database = 'default'")["data"]
    ]
    errors += packverify.ch_table_problems(names)
    return errors


def ch_actual_schema(store: Store) -> dict[str, list[tuple[str, str]]]:
    """Columns per table in position order, from flat `table, position, name, type` rows."""
    placed: dict[str, dict[int, tuple[str, str]]] = {}
    for row in store.ch(canonical.CH_SCHEMA_SQL)["data"]:
        try:
            table, position = str(row["table"]), int(row["position"])
            column = (str(row["name"]), str(row["type"]))
        except (KeyError, TypeError, ValueError):
            raise ValueError("system.columns row lacks table, position, name or type") from None
        if position in placed.setdefault(table, {}):
            raise ValueError(f"{table}: column position {position} appears twice")
        placed[table][position] = column
    return {t: [cols[p] for p in sorted(cols)] for t, cols in placed.items()}


def ch_retention_problems(store: Store, *, enabled: bool) -> list[str]:
    tables = store.ch(
        "SELECT name, create_table_query FROM system.tables WHERE database = currentDatabase()"
    )["data"]
    ddl = {row["name"]: row["create_table_query"] for row in tables}
    errors = []
    for table in canonical.CH_PACK_TABLES:
        query = ddl.get(table)
        if not query:
            errors.append(f"clickhouse {table} has no DDL")
        elif enabled and table in canonical.CH_TTL_TABLES:
            expected = r"\bTTL toStartOfDay\(start_time\) \+ toIntervalDay\(90\)(?: SETTINGS |$)"
            if not re.search(expected, query):
                errors.append(f"clickhouse {table} needs its 90-day TTL")
        elif re.search(r"\bTTL\b", query):
            errors.append(f"clickhouse {table} must have no TTL")
    return errors


def seed_pack(
    cfg: Store,
    rec: Recorder,
    seed_dir: Path,
    migrations: Path,
    digest: str,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    wait: Callable[[Callable[[], Any]], Any] = lambda fn: retry(fn),
    tmp_dir: Path | None = None,
) -> int:
    """Restore a reviewed pack exactly once into a target proven fresh.

    1. the mount must equal the staged digest and pass the pack validators;
    2. the target must be fresh: one clean schema_migrations row at the reviewed restore
       version, all application tables present and empty, no ClickHouse user table at all;
    3. the ClickHouse schema is applied and checked, then TTLs are removed before any insert;
    4. one anchor is chosen; ClickHouse is written, then Postgres in a single transaction.
    A failure after the first ClickHouse insert exits 6: the target is spent, never repaired.
    """
    phase = "seed"
    files, errors = packtrust.verify_mount(seed_dir, digest)
    if not rec.check(
        phase,
        "mounted pack is the staged, reviewed pack (digest, allowlist, content)",
        not errors,
        "; ".join(errors[:4]),
    ):
        return rec.finish("seed")
    latest = latest_migration(migrations)
    wait(lambda: cfg.ch("SELECT 1"))

    def migrated() -> None:
        rows = cfg.pg_rows("SELECT version::text FROM schema_migrations")
        if not rows or not rows[0][0].isdigit() or int(rows[0][0]) < canonical.PG_RESTORE_VERSION:
            raise RuntimeError("postgres migrations not applied yet")

    try:
        wait(migrated)
    except Exception:  # noqa: BLE001 - the strict gate below names exactly what is wrong
        pass
    gate = gate_facts(cfg, latest)
    if not rec.check(
        phase,
        "target is provably fresh (migrations, empty tables, no clickhouse tables)",
        not gate,
        "; ".join(gate[:4]),
    ):
        return rec.finish("seed")

    count = 0
    for schema in sorted((migrations / "clickhouse").glob("*.sql")):
        for stmt in wire.split_statements(schema.read_text()):
            cfg.ch(stmt, fmt=None)
            count += 1
    problems = packverify.ch_schema_problems(ch_actual_schema(cfg))
    problems += ch_retention_problems(cfg, enabled=True)
    if not rec.check(
        phase,
        "clickhouse schema applied and equal to the migration",
        not problems,
        "; ".join(problems[:3]),
    ):
        return rec.finish("seed")

    # The sandbox has no collector on the pack path. Apply the production migrations first
    # to check compatibility, then turn off expiration on these fresh synthetic tables.
    for table in canonical.CH_TTL_TABLES:
        cfg.ch(
            f"ALTER TABLE {table} REMOVE TTL SETTINGS materialize_ttl_after_modify = 0", fmt=None
        )
    problems = ch_retention_problems(cfg, enabled=False)
    if not rec.check(phase, "clickhouse pack tables have no expiration", not problems, problems):
        return rec.finish("seed")

    anchor = packverify.anchor_text(now())
    ch_sql = packverify.apply_anchor(files["clickhouse.sql"].decode(), anchor)
    pg_sql = packverify.apply_anchor(files["postgres.sql"].decode(), anchor)
    ch_stmts = packsql.split_statements(ch_sql, "ch")
    pg_rows = sum(len(p.rows) for p in packsql.parse_inserts(files["postgres.sql"].decode(), "pg"))
    ch_rows = sum(
        len(p.rows) for p in packsql.parse_inserts(files["clickhouse.sql"].decode(), "ch")
    )
    try:
        for stmt in ch_stmts:
            cfg.ch(stmt, fmt=None)
        with tempfile.NamedTemporaryFile(
            "w", suffix=".sql", dir=tmp_dir, delete=False, encoding="ascii"
        ) as fh:
            fh.write(pg_sql)
        try:
            cfg.pg_file(Path(fh.name))
        finally:
            Path(fh.name).unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001 - whatever failed, the target is no longer fresh
        rec.check(phase, PARTIAL_MESSAGE, False, f"{type(e).__name__}")
        rec.finish("seed")
        return PARTIAL_EXIT
    expect_digest = hashlib.sha256(files["restore_expect.json"]).hexdigest()
    rec.check(
        phase,
        "pack restored once (clickhouse, then postgres in one transaction)",
        True,
        f"{count} ddl statements",
    )
    rec.check(phase, "restore expectation pinned", True, f"restore_expect sha256={expect_digest}")
    rec.out(f"RESTORE pg_rows={pg_rows} ch_rows={ch_rows} anchor_ok")
    return rec.finish("seed")


# ── HTTP clients ──


@dataclass
class Resp:
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    tls_version: str = ""

    def header(self, name: str) -> str | None:
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return None

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def text(self) -> str:
        return self.body.decode(errors="replace")


class Client:
    def __init__(self, cfg: LiveConfig, ca_path: str) -> None:
        self.cfg, self.ca_path = cfg, ca_path

    def ssl_context(self, verify: bool = True) -> ssl.SSLContext:
        if verify:
            ctx = ssl.create_default_context(cafile=self.ca_path)
        else:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    def handshake(self, sni: str | None, verify: bool = True) -> str:
        sock = socket.create_connection((self.cfg.listen, self.cfg.https_port), timeout=10)
        try:
            with self.ssl_context(verify).wrap_socket(sock, server_hostname=sni) as tls:
                return tls.version() or ""
        finally:
            sock.close()

    @staticmethod
    def _send(
        conn: http.client.HTTPConnection,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        status, hdrs = resp.status, list(resp.getheaders())
        conn.close()
        return status, hdrs, data

    def edge(
        self,
        method: str,
        path: str,
        *,
        host: str | None = None,
        sni: str | None = None,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> Resp:
        sock = socket.create_connection((self.cfg.listen, self.cfg.https_port), timeout=10)
        tls = self.ssl_context().wrap_socket(sock, server_hostname=sni or self.cfg.name)
        conn = http.client.HTTPConnection(self.cfg.listen, self.cfg.https_port, timeout=15)
        conn.sock = tls
        version = tls.version() or ""
        hdrs = {
            "Host": self.cfg.authority if host is None else host,
            "Connection": "close",
            **(headers or {}),
        }
        status, out_headers, data = self._send(conn, method, path, hdrs, body)
        return Resp(status, out_headers, data, version)

    def plain(
        self,
        method: str,
        path: str,
        *,
        host: str,
        port: int,
        address: str = "127.0.0.1",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> Resp:
        conn = http.client.HTTPConnection(address, port, timeout=15)
        hdrs = {"Host": host, "Connection": "close", **(headers or {})}
        status, out_headers, data = self._send(conn, method, path, hdrs, body)
        return Resp(status, out_headers, data)


@dataclass
class Pacer:
    free: int = 15
    interval: float = PACE_SECONDS
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    count: int = 0
    last: float = 0.0

    def wait(self) -> None:
        self.count += 1
        if self.count > self.free:
            delay = self.interval - (self.clock() - self.last)
            if delay > 0:
                self.sleep(delay)
        self.last = self.clock()


@dataclass
class Ctx:
    cfg: LiveConfig
    rec: Recorder
    client: Client
    manifest: dict[str, Any]
    pacer: Pacer = field(default_factory=Pacer)
    blobs: dict[str, bytes | str] = field(default_factory=dict)
    pages: dict[str, str] = field(default_factory=dict)
    page_links: dict[str, list[str]] = field(default_factory=dict)
    link_errors: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)
    restore: dict[str, Any] | None = None
    mode: str = "smoke"

    @property
    def expect(self) -> dict[str, Any]:
        out: dict[str, Any] = self.manifest["expect"]
        return out

    def collect(self, label: str, resp: Resp) -> None:
        key = label
        while key in self.blobs:
            key += "'"
        self.blobs[key + " headers"] = "\n".join(f"{k}: {v}" for k, v in resp.headers)
        self.blobs[key] = resp.body

    def edge(
        self,
        method: str,
        path: str,
        *,
        limited: bool | None = None,
        collect: bool = True,
        **kw: Any,
    ) -> Resp:
        if limited is None:
            limited = method in ("GET", "HEAD") and not path.startswith("/_next/static/")
        if limited:
            self.pacer.wait()
        resp = self.client.edge(method, path, **kw)
        if collect:
            self.collect(f"{method} {path} [{resp.status}]", resp)
        return resp

    def remember_page(self, path: str, resp: Resp) -> None:
        self.pages[path] = resp.text
        links, errors = audit.link_assets(resp.headers)
        self.page_links[path] = links
        self.link_errors += [f"{path}: {e}" for e in errors]

    def upstream(self, method: str, path: str, *, host: str, **kw: Any) -> Resp:
        resp = self.client.plain(method, path, host=host, port=WEB_PORT, **kw)
        self.collect(f"upstream {method} {path} [{resp.status}]", resp)
        return resp


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00")))


def failed_detail(mismatches: list[str]) -> str:
    return "; ".join(mismatches[:3])


# ── phases ──


def phase_datastores(ctx: Ctx) -> None:
    cfg, rec, p = ctx.cfg, ctx.rec, "datastores"
    who = cfg.pg_rows("SELECT current_user")[0][0]
    rec.check(p, "postgres accepts the generated password (SCRAM)", who == "helix", f"user={who}")
    for label, pw in (("wrong", "x" * 48), ("empty", "")):
        try:
            cfg.pg_rows("SELECT 1", password=pw)
            rec.check(p, f"postgres rejects a {label} password", False)
        except wire.PgError as e:
            rec.check(p, f"postgres rejects a {label} password", e.auth_failed, str(e)[:80])
    rows = cfg.ch("SELECT 1 AS one")["data"]
    rec.check(p, "clickhouse accepts the generated password", rows == [{"one": 1}])
    for label, user, pw in (
        ("wrong password", CH_USER, "x" * 48),
        ("passwordless default user", "default", ""),
    ):
        try:
            cfg.ch("SELECT 1", user=user, password=pw)
            rec.check(p, f"clickhouse rejects {label}", False)
        except wire.ChError as e:
            rec.check(p, f"clickhouse rejects {label}", True, f"http={e.status}")
    rec.check(p, "nats requires authentication", wire.nats_auth_required(NATS_HOST, NATS_PORT))
    ok, detail = wire.nats_probe(NATS_HOST, NATS_PORT, cfg.nats_token)
    rec.check(p, "nats accepts the generated token", ok, detail)
    for label, token in (("no token", None), ("wrong token", "x" * 48)):
        ok, detail = wire.nats_probe(NATS_HOST, NATS_PORT, token)
        rec.check(p, f"nats rejects {label}", not ok, detail)


def read_listeners() -> list[tuple[str, int]]:
    found = audit.parse_proc_net_tcp(Path("/proc/net/tcp").read_text(), v6=False)
    path6 = Path("/proc/net/tcp6")
    if path6.exists():
        found += audit.parse_proc_net_tcp(path6.read_text(), v6=True)
    return found


def non_loopback_addresses() -> list[str]:
    addrs = audit.local_ipv4s(Path("/proc/net/fib_trie").read_text())
    v6 = Path("/proc/net/if_inet6")
    if v6.exists():
        for line in v6.read_text().splitlines():
            raw = line.split()[0]
            ip = socket.inet_ntop(socket.AF_INET6, bytes.fromhex(raw))
            if ip != "::1" and not ip.startswith("fe80"):
                addrs.append(ip)
    return [a for a in addrs if not a.startswith("127.")]


def tcp_connects(address: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((address, port)) == 0


def phase_listeners(ctx: Ctx) -> None:
    cfg, rec, p = ctx.cfg, ctx.rec, "isolation"
    expected = (cfg.https_port, cfg.http_port, WEB_PORT, ORCH_HTTP_PORT, ORCH_GRPC_PORT)
    errs = audit.audit_listeners(read_listeners(), expected)
    rec.check(
        p,
        "namespace listeners are exactly the five expected, all loopback (v4 and v6)",
        not errs,
        "; ".join(errs),
    )
    addrs = non_loopback_addresses()
    rec.check(p, "namespace has a non-loopback address to probe", bool(addrs), ",".join(addrs))
    ports = sorted(set(PROBE_PORTS) | {cfg.https_port, cfg.http_port})
    reachable = [f"{a}:{port}" for a in addrs for port in ports if tcp_connects(a, port)]
    rec.check(
        p,
        f"no port answers on non-loopback addresses ({len(ports)} ports x {len(addrs)})",
        not reachable,
        reachable,
    )


def phase_tls(ctx: Ctx) -> None:
    cfg, rec, c, p = ctx.cfg, ctx.rec, ctx.client, "tls"
    try:
        version = c.handshake(cfg.name)
        rec.check(
            p,
            "chain verifies against the rehearsal CA for the sandbox name",
            version in ("TLSv1.2", "TLSv1.3"),
            version,
        )
    except (ssl.SSLError, OSError) as e:
        rec.check(
            p,
            "chain verifies against the rehearsal CA for the sandbox name",
            False,
            type(e).__name__,
        )
    for label, sni in (("unknown SNI evil.example", "evil.example"), ("no SNI", None)):
        try:
            version = c.handshake(sni, verify=False)
            rec.check(p, f"handshake refused for {label}", False, f"completed with {version}")
        except (ssl.SSLError, OSError) as e:
            rec.check(p, f"handshake refused for {label} (not an HTTP 421)", True, type(e).__name__)
    target = f"{cfg.origin}/x?y=1&z=%20"
    for method in ("GET", "HEAD"):
        r = c.plain(
            method, "/x?y=1&z=%20", host="evil.example", port=cfg.http_port, address=cfg.listen
        )
        rec.check(
            p,
            f"http {method} redirects 308 to the fixed origin, path and query preserved",
            r.status == 308 and r.header("location") == target,
            f"status={r.status}",
        )
    r = c.plain(
        "POST",
        "/x",
        host=cfg.authority,
        port=cfg.http_port,
        address=cfg.listen,
        body=b"{}",
        headers={"Content-Type": "application/json"},
    )
    rec.check(p, "http POST is refused, not redirected", r.status == 403, f"status={r.status}")


def phase_host(ctx: Ctx) -> None:
    cfg, rec, p = ctx.cfg, ctx.rec, "host"
    name, port = cfg.name, cfg.https_port
    good = [
        name,
        f"{name}:{port}",
        name.upper(),
        f"{name.upper()}:{port}",
        f"{name}.",
        f"{name}.:{port}",
    ]
    for host in good:
        r = ctx.edge("GET", "/api/runs", host=host)
        rec.check(p, f"Host {host!r} is accepted", r.status == 200, f"status={r.status}")
    bad = [
        "evil.example",
        f"evil.example:{port}",
        f"{name}:9999",
        f"{name}.evil.example",
        f"127.0.0.1:{port}",
        "localhost",
    ]
    for host in bad:
        r = ctx.edge("GET", "/api/runs", host=host, limited=False)
        rec.check(
            p,
            f"Host {host!r} gets 421 after a valid handshake",
            r.status == 421,
            f"status={r.status}",
        )
    for host in ("", f"{name}@evil.example"):
        r = ctx.edge("GET", "/api/runs", host=host, limited=False)
        rec.check(
            p,
            f"malformed Host {host!r} is refused (nginx 400 or our 421)",
            r.status in (400, 421),
            f"status={r.status}",
        )
    r = ctx.edge(
        "GET",
        "/api/runs",
        headers={
            "X-Forwarded-Host": "evil.example",
            "Authorization": "Bearer attacker",
            "X-Middleware-Subrequest": "middleware",
            "X-Forwarded-For": "6.6.6.6",
        },
    )
    rec.check(
        p,
        "client forwarding and auth headers are overwritten or stripped",
        r.status == 200,
        f"status={r.status}",
    )
    r = ctx.upstream("GET", "/api/runs", host="other.helix.test")
    rec.check(
        p,
        "app middleware still rejects an untrusted Host",
        r.status == 403 and "untrusted host" in r.text,
        f"status={r.status}",
    )
    r = ctx.upstream(
        "GET",
        "/api/runs",
        host="other.helix.test",
        headers={"X-Middleware-Subrequest": "middleware"},
    )
    rec.check(
        p,
        "x-middleware-subrequest does not bypass the Host gate",
        r.status == 403,
        f"status={r.status}",
    )
    r = ctx.upstream("GET", "/api/runs", host=name)
    rec.check(
        p,
        "app trusts the sandbox name (HELIX_TRUSTED_HOSTS wired)",
        r.status == 200,
        f"status={r.status}",
    )


def find_by(rows: Any, key: str, value: str) -> dict[str, Any] | None:
    if not isinstance(rows, list):
        return None
    return next((r for r in rows if isinstance(r, dict) and r.get(key) == value), None)


def page_paths(m: dict[str, Any]) -> list[str]:
    run, ev = m["trace_run_id"], m["eval_ids"][0]
    return [
        "/runs",
        f"/runs/{run}",
        f"/runs/{run}/trace",
        "/evals",
        f"/evals/{ev}",
        "/retrievals",
        "/llm-calls",
        "/finetune-jobs",
        "/embeddings",
    ]


def phase_reads(ctx: Ctx) -> None:
    rec, exp, m, p = ctx.rec, ctx.expect, ctx.manifest, "reads"
    run, ev = m["trace_run_id"], m["eval_ids"][0]
    fj, ej = m["finetune_job_ids"][0], m["embedding_job_ids"][0]
    for path in page_paths(m):
        r = ctx.edge("GET", path)
        ok = r.status == 200 and "text/html" in (r.header("content-type") or "")
        rec.check(p, f"page {path}", ok, f"status={r.status}")
        if ok:
            ctx.remember_page(path, r)
    r = ctx.edge("HEAD", "/api/runs")
    rec.check(p, "HEAD /api/runs is not a 5xx", r.status < 500, f"status={r.status}")

    def get(path: str) -> Any:
        r = ctx.edge("GET", path)
        ok = r.status == 200 and "json" in (r.header("content-type") or "")
        rec.check(p, f"GET {path} returns 200 JSON", ok, f"status={r.status}")
        return r.json() if ok else None

    def matches(label: str, expected: Any, actual: Any) -> None:
        mism = (
            ["missing or empty"]
            if actual is None
            else audit.subset_mismatches(
                packverify.sort_scorers(expected), packverify.sort_scorers(actual), tol=FLOAT_TOL
            )
        )
        rec.check(p, f"{label} exact fields", not mism, failed_detail(mism))

    runs = get("/api/runs")
    for rid, want in exp["runs"].items():
        matches(f"run {rid[:8]} in list", want, find_by(runs, "id", rid))
    detail = get(f"/api/runs/{run}")
    matches("run detail with task tree", exp["run_detail"], detail)
    if detail is not None:
        out = json.loads(base64.b64decode(detail.get("output", "")) or b"null")
        rec.check(p, "run output decodes to the seeded answer", out == exp["run_output"])
    matches(
        "run to cancel in detail",
        exp["mutation_run_detail"],
        get(f"/api/runs/{m['mutation_run_id']}"),
    )
    matches("trace spans", exp["trace"], get(f"/api/runs/{run}/trace"))
    matches("eval summary", exp["eval_summary"], find_by(get("/api/evals"), "eval_id", ev))
    matches("eval events", exp["eval_events"], get(f"/api/evals/{ev}"))
    matches("retrievals", exp["retrievals"], get(f"/api/retrievals?run_id={run}"))
    calls = get(f"/api/llm-calls?run_id={run}")
    matches("llm calls", exp["llm_calls"], calls)
    if calls:
        age = (datetime.now(UTC) - parse_ts(calls[0]["start_time"])).total_seconds()
        rec.check(
            p, "llm call timestamp is fresh (< 15 min old)", 0 <= age < 900, f"age_s={int(age)}"
        )
    matches(
        "finetune job in list", exp["finetune_job"], find_by(get("/api/finetune-jobs"), "id", fj)
    )
    matches("finetune job", exp["finetune_job"], get(f"/api/finetune-jobs/{fj}"))
    matches(
        "embedding job in list", exp["embedding_job"], find_by(get("/api/embedding-jobs"), "id", ej)
    )
    matches("embedding job", exp["embedding_job"], get(f"/api/embedding-jobs/{ej}"))
    phase_clickhouse_typed(ctx)


def phase_clickhouse_typed(ctx: Ctx) -> None:
    cfg, rec, exp, p = ctx.cfg, ctx.rec, ctx.expect, "reads"
    run = ctx.manifest["trace_run_id"]
    cols = ", ".join(exp["clickhouse_llm_call_types"])
    res = cfg.ch(
        f"SELECT {cols}, dateDiff('second', start_time, now64(9, 'UTC')) AS age_seconds "
        f"FROM llm_calls WHERE run_id = '{run}' ORDER BY start_time DESC, span_id LIMIT 1"
    )
    types = {c["name"]: c["type"] for c in res["meta"]}
    wrong = {
        k: types.get(k) for k, v in exp["clickhouse_llm_call_types"].items() if types.get(k) != v
    }
    rec.check(p, "clickhouse llm_calls column types match the migration", not wrong, wrong)
    row = dict(res["data"][0]) if res["data"] else {}
    for key, typ in types.items():
        if typ.startswith("Decimal") and key in row:
            row[key] = float(row[key])
    mism = audit.subset_mismatches(exp["clickhouse_llm_call_row"], row, tol=FLOAT_TOL)
    rec.check(p, "clickhouse typed row exact fields", not mism, failed_detail(mism))
    age = int(row.get("age_seconds", -1))
    rec.check(p, "clickhouse row timestamp is fresh (< 15 min old)", 0 <= age < 900, f"age_s={age}")
    counts = {t: int(cfg.ch(f"SELECT count() AS c FROM {t}")["data"][0]["c"]) for t in CH_TABLES}
    rec.check(p, "clickhouse seeded row counts", counts == exp["clickhouse_counts"], counts)


def pg_snapshot_sql() -> str:
    parts = [
        f"SELECT '{t}', count(*)::text, "
        f"md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')) FROM {t} x"
        for t in PG_TABLES
    ]
    parts.append(
        "SELECT 'run_status', count(*)::text, "
        "string_agg(id::text || ':' || status::text, ',' ORDER BY id) FROM runs"
    )
    return " UNION ALL ".join(parts)


def state_snapshot(cfg: LiveConfig) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    for name, count, digest in cfg.pg_rows(pg_snapshot_sql()):
        snap[f"pg.{name}"] = [int(count), digest]
    for t in CH_TABLES:
        snap[f"ch.{t}"] = int(cfg.ch(f"SELECT count() AS c FROM {t}")["data"][0]["c"])
    with urllib.request.urlopen(f"{NATS_MON}/jsz", timeout=5) as resp:  # noqa: S310
        snap["nats.messages"] = json.loads(resp.read()).get("messages")
    return snap


def phase_pack(ctx: Ctx) -> None:
    """SBX-03: what was restored equals the reviewed pack, field by field, with zero spend."""
    cfg, rec, p = ctx.cfg, ctx.rec, "pack"
    if ctx.restore is None:
        if ctx.mode == "pack":
            rec.check(p, "a pack run has its verified restore expectation", False, "missing")
        else:
            rec.check(p, "pack format 1: n/a (the smoke seed has no restore_expect)", True)
        return
    retention = ch_retention_problems(cfg, enabled=False)
    rec.check(p, "clickhouse pack tables still have no expiration", not retention, retention)
    pg_rows = {t: cfg.pg_json(packverify.pg_select(t)) for t in canonical.PG_PACK_TABLES}
    ch_rows = {t: cfg.ch(packverify.ch_select(t))["data"] for t in canonical.CH_PACK_TABLES}
    errors, anchor = packverify.compare_restore(ctx.restore, pg_rows, ch_rows, datetime.now(UTC))
    total = sum(len(v) for v in pg_rows.values()) + sum(len(v) for v in ch_rows.values())
    rec.check(
        p,
        f"all {total} restored rows equal restore_expect (exact fields, floats within tolerance)",
        not errors,
        errors[:3],
    )
    rec.check(
        p,
        "every timestamp in both stores shares one anchor, set within the last 15 minutes",
        anchor is not None and not any("anchor" in e for e in errors),
        anchor.isoformat() if anchor else "",
    )
    union = " UNION ALL ".join(
        f"SELECT '{t}', count(*)::text FROM {t}" for t in canonical.PG_UNTOUCHED_TABLES
    )
    untouched = packverify.untouched_problems({n: int(c) for n, c in cfg.pg_rows(union)})
    rec.check(
        p,
        f"the {len(canonical.PG_UNTOUCHED_TABLES)} application tables the pack never writes "
        "are still empty",
        not untouched,
        untouched[:3],
    )
    calls = cfg.ch("SELECT trace_id, span_id, toString(cost_usd) AS cost_usd FROM llm_calls")[
        "data"
    ]
    spans = cfg.ch(
        "SELECT trace_id, span_id, attributes['cache_hit'] AS cache_hit, "
        "attributes['cost_usd'] AS span_cost FROM spans WHERE kind = 'llm'"
    )["data"]
    problems = packverify.check_spend(
        calls, spans, int(ctx.expect["clickhouse_counts"]["llm_calls"])
    )
    rec.check(
        p,
        f"uncached spend is exactly zero ({len(calls)} llm_calls joined one-to-one to llm spans)",
        not problems,
        problems[:3],
    )
    total_cost = cfg.ch("SELECT toString(sum(cost_usd)) AS total FROM llm_calls")["data"][0][
        "total"
    ]
    rec.check(p, "sum(cost_usd) over all restored calls is 0", Decimal(total_cost) == 0, total_cost)
    run = ctx.manifest["trace_run_id"]
    r = ctx.edge("GET", f"/api/runs/{run}")
    want = next(row["output"] for row in ctx.restore["pg"]["runs"] if row["id"] == run)
    try:
        decoded = json.loads(base64.b64decode(r.json().get("output", "")) or b"null")
    except (ValueError, KeyError):
        decoded = None
    rec.check(
        p,
        "BFF run output decodes to the remote envelope {result: str(answer)} "
        "(checked apart from the DB)",
        r.status == 200
        and decoded == want
        and isinstance(decoded, dict)
        and set(decoded) == {"result"},
        f"status={r.status}",
    )


def phase_mutations(ctx: Ctx) -> None:
    cfg, rec, exp, p = ctx.cfg, ctx.rec, ctx.expect, "mutations"
    a, b = ctx.manifest["trace_run_id"], ctx.manifest["mutation_run_id"]
    before = state_snapshot(cfg)
    pg_counts = {t: before[f"pg.{t}"][0] for t in exp["postgres_counts"]}
    rec.check(
        p, "baseline postgres counts match the seed", pg_counts == exp["postgres_counts"], pg_counts
    )
    json_h = {"Content-Type": "application/json"}
    matrix: list[tuple[str, str, bytes | None, dict[str, str]]] = [
        ("POST", "/api/finetune-jobs", b'{"train_split":"x","eval_split":"y"}', json_h),
        ("POST", f"/api/runs/{b}/cancel", None, {}),
        ("POST", "/api/runs", b'{"workflow_name":"x","input":{}}', json_h),
        ("POST", "/runs", b"{}", json_h),
        ("PUT", f"/api/runs/{a}", b"{}", json_h),
        ("PATCH", f"/api/runs/{a}", b"{}", json_h),
        ("DELETE", f"/api/runs/{a}", None, {}),
        (
            "OPTIONS",
            "/api/runs",
            None,
            {"Origin": cfg.origin, "Access-Control-Request-Method": "POST"},
        ),
    ]
    for method, path, body, headers in matrix:
        r = ctx.edge(method, path, body=body, headers=headers)
        ok = r.status == 403 and "read-only sandbox" in r.text
        rec.check(
            p,
            f"{method} {path.replace(a, '<run>').replace(b, '<run>')} is refused at the edge",
            ok,
            f"status={r.status}",
        )
    after = state_snapshot(cfg)
    diff = sorted(k for k in before if before[k] != after[k])
    rec.check(p, "postgres, clickhouse and nats state unchanged after the matrix", not diff, diff)
    r = ctx.upstream(
        "POST",
        "/api/finetune-jobs",
        host=cfg.name,
        headers={"Origin": "https://evil.example", "Content-Type": "application/json"},
        body=b"not-json",
    )
    rec.check(
        p,
        "upstream CSRF guard rejects a cross-origin POST (control)",
        r.status == 403 and "cross-origin" in r.text,
        f"status={r.status}",
    )
    final = state_snapshot(cfg)
    diff = sorted(k for k in before if before[k] != final[k])
    rec.check(p, "state still unchanged after the upstream control", not diff, diff)


def phase_disclosure(ctx: Ctx) -> None:
    cfg, rec, p = ctx.cfg, ctx.rec, "disclosure"
    expected_pages = set(page_paths(ctx.manifest))
    rec.check(
        p,
        "every exercised page was captured for asset discovery",
        set(ctx.pages) == expected_pages,
        sorted(expected_pages - set(ctx.pages)),
    )

    def fetch(path: str) -> tuple[int, list[tuple[str, str]], bytes]:
        resp = ctx.client.edge("GET", path)
        return resp.status, resp.headers, resp.body

    report = audit.collect_assets(ctx.pages, fetch, extra_refs=ctx.page_links)
    report.errors += ctx.link_errors
    for path, (status, headers, body) in report.fetched.items():
        ctx.collect(f"asset {path} [{status}]", Resp(status, headers, body))
    ctx.assets = [path for path, (status, _, _) in report.fetched.items() if status == 200]
    rec.check(
        p,
        f"each of {len(ctx.pages)} pages references static assets",
        bool(report.per_page) and all(report.per_page.values()),
        {k: v for k, v in report.per_page.items() if not v},
    )
    rec.check(
        p,
        f"all {len(report.fetched)} referenced assets returned 200 (none skipped, no cap)",
        not report.errors,
        report.errors[:5],
    )
    for path in ("/.env", "/infra/sandbox/.local/sandbox.env"):
        r = ctx.edge("GET", path)
        rec.check(p, f"{path} is not served", r.status != 200, f"status={r.status}")
    header_blobs = {k: v for k, v in ctx.blobs.items() if k.endswith(" headers")}
    bad_hdr = sorted(
        k
        for k, v in header_blobs.items()
        if re.search(r"(?im)^(authorization|x-powered-by):", str(v))
    )
    rec.check(p, "no Authorization or X-Powered-By response header", not bad_hdr, bad_hdr[:3])
    bad_server = sorted(
        k for k, v in header_blobs.items() if re.search(r"(?im)^server:.*\d", str(v))
    )
    rec.check(p, "Server header carries no version", not bad_server, bad_server[:3])
    findings = audit.scan_secrets(ctx.blobs, cfg.secrets)
    rec.check(
        p,
        f"no secret value, dev default or bearer token in {len(ctx.blobs)} collected responses",
        not findings,
        findings[:5],
    )
    dsns = audit.find_dsns(ctx.blobs)
    rec.check(
        p,
        f"no datastore DSN or endpoint (with or without credentials) in {len(ctx.blobs)} responses",
        not dsns,
        dsns[:5],
    )


def phase_ratelimit(ctx: Ctx) -> None:
    rec, p = ctx.rec, "ratelimit"
    time.sleep(45)  # let the bucket refill completely (21 tokens at 1 per 2 s)
    statuses = [
        ctx.edge("GET", "/api/runs", limited=False, collect=False).status for _ in range(40)
    ]
    leading = next((i for i, s in enumerate(statuses) if s != 200), len(statuses))
    rec.check(
        p,
        "per-IP limit: burst then 429",
        audit.expect_ratelimit(statuses, RATE_BURST),
        f"leading_200={leading} 429s={statuses.count(429)}",
    )
    asset = next((a for a in ctx.assets if urlsplit(a).path.endswith(".js")), None)
    if asset:
        codes = [ctx.edge("GET", asset, limited=False, collect=False).status for _ in range(30)]
        rec.check(
            p,
            "static assets are exempt while the bucket is empty",
            set(codes) == {200},
            sorted(set(codes)),
        )
    else:
        rec.check(
            p, "static assets are exempt while the bucket is empty", False, "no asset discovered"
        )
    time.sleep(6)
    r = ctx.edge("GET", "/api/runs", limited=False, collect=False)
    rec.check(p, "limit recovers after the bucket refills", r.status == 200, f"status={r.status}")


def phase_error_path(ctx: Ctx) -> None:
    cfg, rec, p = ctx.cfg, ctx.rec, "error-path"
    time.sleep(8)
    r = ctx.edge("GET", "/api/runs")
    rec.check(
        p,
        "edge returns a fixed sanitized 503 when the orchestrator is down",
        r.status == 503 and r.text == '{"error":"upstream unavailable"}',
        f"status={r.status}",
    )
    up = ctx.upstream("GET", "/api/runs", host=cfg.name)
    rec.check(p, "app itself fails with a 5xx", up.status >= 500, f"status={up.status}")
    for label, resp in (("edge", r), ("app", up)):
        leaks = audit.scan_secrets(
            {label: resp.body, f"{label} headers": str(resp.headers)}, cfg.secrets
        )
        dsns = audit.find_dsns({label: resp.body, f"{label} headers": str(resp.headers)})
        trace = STACK_MARKERS.search(resp.text)
        rec.check(
            p,
            f"{label} error body has no secret, datastore DSN or endpoint, or stack trace",
            not leaks and not dsns and not trace,
            leaks or dsns or (trace.group(0) if trace else ""),
        )


# SBX-04 synthetic canary. The values are pinned to worker/helix/worker/canary.py by
# test_canary_phase.py; the verifier image carries no worker code, so they are repeated here.
CANARY_WORKFLOW = "sandbox_canary"
CANARY_SUBMITTED_BY = "synthetic canary (no model, not a live workflow)"
CANARY_TIMEOUT = 90.0


def canary_probe(now: datetime) -> str:
    return "canary-" + now.strftime("%Y%m%dT%H%M%SZ")


def canary_result_errors(out: Any, probe: str) -> list[str]:
    """Every way a completed canary output differs from the synthetic-only contract."""
    if not isinstance(out, dict):
        return [f"output is not an object: {type(out).__name__}"]
    want = {
        "synthetic": True,
        "kind": CANARY_WORKFLOW,
        "probe": probe,
        "probe_sha256": hashlib.sha256(probe.encode()).hexdigest(),
        "model_calls": 0,
        "cost_usd": 0,
    }
    errors = [f"{k}={out.get(k)!r}, want {v!r}" for k, v in want.items() if out.get(k) != v]
    extra = sorted(set(out) - set(want) - {"note"})
    return errors + ([f"unexpected keys {extra}"] if extra else [])


def phase_canary(ctx: Ctx) -> None:
    cfg, rec, p = ctx.cfg, ctx.rec, "canary"
    if not rec.check(p, "canary runs only on a smoke stack, never on a pack", ctx.mode == "smoke"):
        return

    def llm_rows() -> int:
        return int(cfg.ch("SELECT count() AS n FROM llm_calls")["data"][0]["n"])

    calls_before = llm_rows()
    probe = canary_probe(datetime.now(UTC))
    body = json.dumps(
        {"workflow_name": CANARY_WORKFLOW, "input": {"probe": probe},
         "submitted_by": CANARY_SUBMITTED_BY}
    ).encode()  # fmt: skip
    api = {"Authorization": f"Bearer {cfg.api_token}", "Content-Type": "application/json"}
    created = ctx.client.plain(
        "POST", "/api/v1/runs", host=f"127.0.0.1:{ORCH_HTTP_PORT}", port=ORCH_HTTP_PORT,
        headers=api, body=body,
    )  # fmt: skip
    ok = created.status == 201
    rec.check(p, "operator-side create of a labelled canary run", ok, f"status={created.status}")
    if not ok:
        return
    run_id = str(created.json()["id"])

    def finished() -> dict[str, Any]:
        r = ctx.client.plain(
            "GET", f"/api/v1/runs/{run_id}", host=f"127.0.0.1:{ORCH_HTTP_PORT}",
            port=ORCH_HTTP_PORT, headers={"Authorization": api["Authorization"]},
        )  # fmt: skip
        d: dict[str, Any] = r.json()
        if d.get("status") not in ("succeeded", "failed", "cancelled"):
            raise SandboxError(f"run still {d.get('status')}")
        return d

    try:
        detail = retry(finished, timeout=CANARY_TIMEOUT)
    except Exception as e:
        rec.check(p, "canary run reaches a terminal state", False, str(e)[:200])
        return
    rec.check(p, "canary run succeeded", detail.get("status") == "succeeded", detail.get("status"))
    tasks = detail.get("tasks") or []
    rec.check(
        p,
        "exactly one task, the synthetic root, succeeded",
        len(tasks) == 1 and tasks[0].get("status") == "succeeded",
        [t.get("status") for t in tasks],
    )
    out = json.loads(base64.b64decode(detail.get("output") or "") or b"null")
    errs = canary_result_errors(out, probe)
    rec.check(p, "output is the synthetic-only contract", not errs, "; ".join(errs[:3]))

    listed = ctx.edge("GET", "/api/runs")
    row = find_by(listed.json(), "id", run_id) if listed.status == 200 else None
    rec.check(
        p,
        "visible through the read-only edge, labelled synthetic",
        row is not None
        and row.get("submitted_by") == CANARY_SUBMITTED_BY
        and row.get("status") == "succeeded",
        row and {k: row.get(k) for k in ("status", "submitted_by")},
    )
    via_edge = ctx.edge("GET", f"/api/runs/{run_id}")
    edge_out = (
        json.loads(base64.b64decode(via_edge.json().get("output") or "") or b"null")
        if via_edge.status == 200
        else None
    )
    rec.check(p, "edge detail shows the same synthetic output", edge_out == out)
    page = ctx.edge("GET", "/runs")
    rec.check(p, "/runs page serves", page.status == 200, f"status={page.status}")
    calls_after = llm_rows()
    rec.check(
        p,
        "no model call was recorded (llm_calls unchanged)",
        calls_after == calls_before,
        f"before={calls_before} after={calls_after}",
    )
    rec.out(f"CANARY run={run_id} probe={probe} status={detail.get('status')}")


MAIN_PHASES: tuple[tuple[str, Callable[[Ctx], None]], ...] = (
    ("datastores", phase_datastores),
    ("isolation", phase_listeners),
    ("tls", phase_tls),
    ("host", phase_host),
    ("reads", phase_reads),
    ("pack", phase_pack),
    ("mutations", phase_mutations),
    ("disclosure", phase_disclosure),
    ("ratelimit", phase_ratelimit),
)


def cmd_live(phases: str, manifest_path: Path) -> int:
    mode, digest = run_mode(os.environ)
    cfg = LiveConfig.from_env(os.environ)
    rec = Recorder(secrets=cfg.secrets)
    restore: dict[str, Any] | None = None
    if mode == "pack":
        files, errors = packtrust.verify_mount(manifest_path.parent, digest)
        if not rec.check(
            "pack", "mounted pack equals the staged digest", not errors, "; ".join(errors[:3])
        ):
            return rec.finish(f"live {phases}")
        manifest, restore = (
            json.loads(files["manifest.json"]),
            json.loads(files["restore_expect.json"]),
        )
    else:
        manifest = read_manifest(manifest_path.parent)
        if not manifest or "pack_format" in manifest:
            rec.check("pack", "a smoke run reads a smoke manifest", False, "pack or unreadable")
            return rec.finish(f"live {phases}")
    ctx = Ctx(cfg, rec, Client(cfg, CA_PATH), manifest, restore=restore, mode=mode)
    selected = {
        "main": MAIN_PHASES,
        "canary": (("canary", phase_canary),),
        "error-path": (("error-path", phase_error_path),),
    }[phases]
    for name, fn in selected:
        try:
            fn(ctx)
        except Exception as e:  # a crashed phase is a failed phase, never a silent skip
            rec.check(
                name, "phase completed without an exception", False, f"{type(e).__name__}: {e}"
            )
    code = rec.finish(f"live {phases}")
    print(rec.evidence({"phases": phases, "pack": manifest["pack"], "edge": cfg.authority}))
    return code


# ── CLI ──


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("run-acquire")
    s.add_argument("--owner-pid", type=int, required=True)
    s.add_argument("--pid-kind", choices=("winpid", "native"), required=True)
    s.add_argument("--shell", action="store_true")
    s.add_argument("--pack", default=None)
    s.add_argument("--pack-commit", default=None)
    s.add_argument("--local-images", action="store_true")
    s = sub.add_parser("run-status")
    s.add_argument("--field", default="run_id")
    s = sub.add_parser("run-cleanup")
    s.add_argument("--run", required=True)
    group = s.add_mutually_exclusive_group(required=True)
    group.add_argument("--token")
    group.add_argument("--recover", action="store_true")
    s = sub.add_parser("compose")
    s.add_argument("--env-file", required=True)
    s.add_argument("args", nargs=argparse.REMAINDER)
    s = sub.add_parser("static")
    s.add_argument("--env-file", default=None)
    s = sub.add_parser("preflight")
    s.add_argument("--env-file", required=True)
    s = sub.add_parser("host-ports")
    s.add_argument("--env-file", required=True)
    s.add_argument("--out", required=True)
    s = sub.add_parser("host-audit")
    s.add_argument("--env-file", required=True)
    s.add_argument("--baseline", required=True)
    for name in ("fresh-target", "fresh-volumes", "image-check"):
        s = sub.add_parser(name)
        s.add_argument("--env-file", required=True)
    s = sub.add_parser("redact")
    s.add_argument("--env-file", default=None)
    s = sub.add_parser("seed")
    s.add_argument("--seed-dir", default=SEED_DIR)
    s.add_argument("--migrations", default=MIGRATIONS_DIR)
    s = sub.add_parser("live")
    s.add_argument("--phases", choices=("main", "canary", "error-path"), default="main")
    s.add_argument("--manifest", default=f"{SEED_DIR}/manifest.json")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)

    def env_path() -> Path:
        p = Path(ns.env_file)
        return p if p.is_absolute() else repo_root() / p

    try:
        if ns.cmd == "run-acquire":
            return cmd_run_acquire(
                ns.owner_pid,
                ns.shell,
                ns.pid_kind,
                pack=ns.pack,
                pack_commit=ns.pack_commit,
                local_images=ns.local_images,
            )
        if ns.cmd == "run-status":
            return cmd_run_status(ns.field)
        if ns.cmd == "run-cleanup":
            return cmd_run_cleanup(ns.run, ns.token, ns.recover)
        if ns.cmd == "compose":
            args = ns.args[1:] if ns.args[:1] == ["--"] else ns.args
            return run_compose(env_path(), args).returncode
        if ns.cmd == "static":
            return cmd_static(Path(ns.env_file) if ns.env_file else None)
        if ns.cmd == "preflight":
            return preflight_checks(env_path()).finish("preflight")
        if ns.cmd == "host-ports":
            return cmd_host_ports(env_path(), Path(ns.out))
        if ns.cmd == "host-audit":
            return cmd_host_audit(env_path(), Path(ns.baseline))
        if ns.cmd == "fresh-target":
            return cmd_fresh_target(env_path())
        if ns.cmd == "fresh-volumes":
            return cmd_fresh_volumes(env_path())
        if ns.cmd == "image-check":
            return cmd_image_check(env_path())
        if ns.cmd == "redact":
            return cmd_redact(env_path() if ns.env_file else None)
        if ns.cmd == "seed":
            return cmd_seed(Path(ns.seed_dir), Path(ns.migrations))
        return cmd_live(ns.phases, Path(ns.manifest))
    except SandboxError as e:
        print(f"refused: {audit.redact(str(e), [])}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
