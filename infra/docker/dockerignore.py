"""Offline model of the docker build-context ignore rules, and a guard for stray files.

Docker's .dockerignore semantics (patterns relative to the context root, last match wins,
`!` re-includes, a pattern that matches a parent directory excludes its children, `**`
spans directories, a single `*` stays inside one path segment) are modelled closely enough
to answer one question without a daemon: could this file end up in the build context?
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path


def _compile(pattern: str) -> re.Pattern[str]:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out)


def parse_rules(text: str) -> list[tuple[bool, re.Pattern[str]]]:
    rules: list[tuple[bool, re.Pattern[str]]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        line = line.removeprefix("!").strip().strip("/")
        rules.append((negate, _compile(line)))
    return rules


def included(path: str, rules: list[tuple[bool, re.Pattern[str]]]) -> bool:
    """True if `path` (posix, relative to the context root) is sent to the daemon."""
    parts = path.strip("/").split("/")
    candidates = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    keep = True
    for negate, rx in rules:
        if any(rx.fullmatch(c) for c in candidates):
            keep = negate
    return keep


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True
    ).stdout.decode()
    return [e for e in out.split("\0") if e]


def context_files(root: Path, ignore_file: Path) -> list[str]:
    """Tracked files that the build context carries."""
    rules = parse_rules(ignore_file.read_text())
    return [p for p in tracked_files(root) if included(p, rules)]


def context_leaks(root: Path, ignore_file: Path) -> list[str]:
    """Untracked files or directories (ignored or not) that the build context would include."""
    rules = parse_rules(ignore_file.read_text())
    proc = subprocess.run(
        ["git", "ls-files", "--others", "--directory", "-z"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return ["git ls-files failed; cannot check the build context for untracked files"]
    entries = [e for e in proc.stdout.decode().split("\0") if e]
    return [
        f"untracked path would enter the build context: {e}" for e in entries if included(e, rules)
    ]
