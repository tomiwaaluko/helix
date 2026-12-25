"""Isolation and environment checks for the SBX-03 generator (stdlib only).

Read-only witnesses: nothing here sends a packet. `netless_problems` reads the process's own
network namespace from /proc/net; `env_problems` names the variables a generation or replay
run refuses to inherit.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

FORBIDDEN_ENV = (
    "HELIX_ENV",
    "HELIX_LLM_CACHE",
    "HELIX_HOLDOUT_UNLOCK",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "REDIS_URL",
    "S3_ENDPOINT",
)


def netless_problems(proc_net: Path = Path("/proc/net")) -> list[str]:
    """Why this process is NOT network-denied. Reads only local files; sends no packet.

    /proc/net follows the reading process's own network namespace (unlike /sys/class/net,
    which shows the namespace sysfs was mounted in), so it is the right witness.
    """
    dev = proc_net / "dev"
    if not dev.is_file():
        return [f"{dev} is not readable: this is not a Linux network namespace"]
    names = [ln.split(":")[0].strip() for ln in dev.read_text().splitlines()[2:] if ":" in ln]
    problems = [f"interface {n} is present" for n in names if n != "lo"]
    route = proc_net / "route"
    if route.is_file():
        rows = route.read_text().splitlines()[1:]
        problems += [
            f"ipv4 route via {r.split()[0]}" for r in rows if r.split() and r.split()[0] != "lo"
        ]
    route6 = proc_net / "ipv6_route"
    if route6.is_file():
        for line in route6.read_text().splitlines():
            if line.split() and line.split()[-1] != "lo":
                problems.append(f"ipv6 route via {line.split()[-1]}")
    return problems


def env_problems(environ: Mapping[str, str]) -> list[str]:
    out = [f"{name} is set" for name in FORBIDDEN_ENV if name in environ]
    out += [f"{name} is set" for name in sorted(environ) if name.endswith("_API_KEY")]
    return out


WORKER_MODULES = ("helix", "qdrant_client", "rank_bm25", "aiosqlite", "httpx")


def worker_env_missing() -> str | None:
    """None when the worker's public dependencies import here, else what is missing."""
    import importlib.util

    missing = [m for m in WORKER_MODULES if importlib.util.find_spec(m) is None]
    if missing:
        return "worker environment is missing: " + ", ".join(missing)
    return None
