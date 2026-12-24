"""Measure the sandbox topology's memory and disk footprint on a CI runner (SBX-01).

Stdlib only, Linux only. Not part of the rehearsal: it only reads /proc, `df` and
`docker stats`, and never starts, stops or changes a container.

    python scripts/sandbox_footprint.py sample --out samples.jsonl --stop stop.flag
    python scripts/sandbox_footprint.py summary --samples samples.jsonl --images images.json \
        --out footprint.json
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

UNITS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
}
SIZE = re.compile(r"^\s*([0-9.]+)\s*([a-zA-Z]+)\s*$")


def parse_size(text: str) -> int:
    m = SIZE.match(text)
    if not m:
        raise ValueError(f"unparseable size: {text!r}")
    return int(float(m.group(1)) * UNITS[m.group(2).lower()])


def meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            out[key] = int(parts[0]) * 1024
    return out


def container_mem() -> dict[str, int]:
    proc = subprocess.run(
        ["docker", "stats", "--no-stream", "--format", "{{json .}}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    found: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        used = str(row.get("MemUsage", "")).split("/")[0]
        try:
            found[str(row["Name"])] = parse_size(used)
        except (KeyError, ValueError):
            continue
    return found


def sample(out: Path, stop: Path, interval: float) -> int:
    with out.open("a") as f:
        while not stop.exists():
            mi = meminfo()
            disk = shutil.disk_usage("/")
            row: dict[str, Any] = {
                "t": time.time(),
                "host_used": mi["MemTotal"] - mi["MemAvailable"],
                "host_total": mi["MemTotal"],
                "disk_used": disk.used,
            }
            # A container that vanishes mid-call, or a slow daemon, must not end the sampling.
            try:
                row["containers"] = container_mem()
            except Exception as e:  # noqa: BLE001
                row["containers"], row["error"] = {}, f"{type(e).__name__}: {e}"[:200]
            f.write(json.dumps(row) + "\n")
            f.flush()
            time.sleep(interval)
    return 0


def service_of(name: str) -> str:
    # compose names containers <project>-<service>-<n>; one-off runs add -run-<id>.
    m = re.match(r"^helix-sbx-[0-9a-f]+-(.+?)-(?:run-[0-9a-f]+|\d+)$", name)
    return m.group(1) if m else name


def summary(samples: Path, images: Path, out: Path) -> int:
    rows = [json.loads(ln) for ln in samples.read_text().splitlines() if ln.strip()]
    if not rows:
        print("no samples", file=sys.stderr)
        return 1
    base = rows[0]
    peak_per_service: dict[str, int] = {}
    peak_sum = 0
    for r in rows:
        total = 0
        for name, mem in r["containers"].items():
            svc = service_of(name)
            peak_per_service[svc] = max(peak_per_service.get(svc, 0), mem)
            total += mem
        peak_sum = max(peak_sum, total)
    mib = 1024**2
    image_rows = json.loads(images.read_text())
    report = {
        "samples": len(rows),
        "sample_errors": sum(1 for r in rows if "error" in r),
        "seconds": round(rows[-1]["t"] - base["t"]),
        "host_total_mib": base["host_total"] // mib,
        "host_used_before_mib": base["host_used"] // mib,
        "host_used_peak_mib": max(r["host_used"] for r in rows) // mib,
        "containers_sum_peak_mib": peak_sum // mib,
        "per_service_peak_mib": {
            k: v // mib for k, v in sorted(peak_per_service.items())
        },
        "disk_used_before_gib": round(base["disk_used"] / 1024**3, 2),
        "disk_used_peak_gib": round(max(r["disk_used"] for r in rows) / 1024**3, 2),
        "disk_runtime_growth_mib": (
            max(r["disk_used"] for r in rows) - base["disk_used"]
        )
        // mib,
        "images": image_rows,
        "images_required_mib": sum(
            int(i.get("size", 0)) for i in image_rows if i.get("need") != "optional"
        )
        // mib,
        "images_optional_mib": sum(
            int(i.get("size", 0)) for i in image_rows if i.get("need") == "optional"
        )
        // mib,
    }
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample")
    s.add_argument("--out", type=Path, required=True)
    s.add_argument("--stop", type=Path, required=True)
    s.add_argument("--interval", type=float, default=2.0)
    m = sub.add_parser("summary")
    m.add_argument("--samples", type=Path, required=True)
    m.add_argument("--images", type=Path, required=True)
    m.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    if a.cmd == "sample":
        return sample(a.out, a.stop, a.interval)
    return summary(a.samples, a.images, a.out)


if __name__ == "__main__":
    sys.exit(main())
