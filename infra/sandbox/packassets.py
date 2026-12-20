"""Disk-cache assets of the SBX-03 pack (stdlib only): dump, serialise and restore.

`llm_cache.jsonl` holds one `{"key", "value"}` line per cache entry, sorted by key. Restoring
writes each value exactly as `LLMCache.put` would (`json.dumps(value)`, value key order kept),
so a restored directory is indistinguishable from one a generation run produced.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

KEY_RE = re.compile(r"^[0-9a-f]{64}$")
CACHE_SUBDIR = "llm_cache"


def dump_cache(cache_dir: Path) -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(cache_dir.glob("*.json")):
        if not KEY_RE.match(path.stem):
            raise ValueError(f"unexpected cache file name {path.name}")
        entries.append((path.stem, json.loads(path.read_text(encoding="utf-8"))))
    return entries


def serialise(entries: list[tuple[str, dict[str, Any]]]) -> bytes:
    keys = [k for k, _ in entries]
    if keys != sorted(set(keys)):
        raise ValueError("cache entries must be unique and sorted by key")
    lines = [
        json.dumps({"key": k, "value": v}, separators=(",", ":"), ensure_ascii=True)
        for k, v in entries
    ]
    return ("\n".join(lines) + "\n").encode("ascii")


def parse(data: bytes) -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    for n, line in enumerate(data.decode("ascii").splitlines(), 1):
        row = json.loads(line)
        if sorted(row) != ["key", "value"] or not KEY_RE.match(str(row["key"])):
            raise ValueError(f"llm_cache.jsonl line {n}: malformed entry")
        if not isinstance(row["value"], dict):
            raise ValueError(f"llm_cache.jsonl line {n}: value is not an object")
        entries.append((row["key"], row["value"]))
    keys = [k for k, _ in entries]
    if keys != sorted(set(keys)):
        raise ValueError("llm_cache.jsonl is not sorted by unique key")
    return entries


def restore(pack: Path, data_dir: Path) -> int:
    """Write the pack's cache into `<data_dir>/llm_cache`; refuses a non-empty data directory."""
    if data_dir.exists() and any(data_dir.iterdir()):
        raise FileExistsError(f"{data_dir} is not empty; restore needs a fresh data directory")
    entries = parse((pack / "llm_cache.jsonl").read_bytes())
    target = data_dir / CACHE_SUBDIR
    target.mkdir(parents=True)
    for key, value in entries:
        (target / f"{key}.json").write_text(json.dumps(value), encoding="utf-8")
    return len(entries)
