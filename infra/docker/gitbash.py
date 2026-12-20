"""Finds a POSIX bash that can run the repo's shell scripts, without changing any global setting.

On Windows a bare `bash` often resolves to C:\\Windows\\System32\\bash.exe, the WSL launcher, which
needs a distro and sees different paths. The harness never trusts that name: it probes candidates
(`uname -s` must say MINGW or MSYS on Windows) and picks Git for Windows' bash, found through
HELIX_GIT_BASH, git's own install directory, or the standard install locations.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path


def is_posix_bash(path: str, nt: bool | None = None) -> bool:
    nt = os.name == "nt" if nt is None else nt
    try:
        out = subprocess.run(
            [path, "-c", "uname -s"], capture_output=True, text=True, timeout=30
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out.startswith(("MINGW", "MSYS")) if nt else bool(out)


def candidates(env: Mapping[str, str], which: Callable[[str], str | None], nt: bool) -> list[str]:
    if not nt:
        found = which("bash")
        return [found] if found else []
    out: list[str] = []
    git = which("git")
    if git:
        here = Path(git).parent
        for root in (here, *list(here.parents)[:3]):
            out += [str(root / "bin" / "bash.exe"), str(root / "usr" / "bin" / "bash.exe")]
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LocalAppData"):
        base = env.get(var)
        if base:
            sub = Path("Programs") / "Git" if var == "LocalAppData" else Path("Git")
            out.append(str(Path(base) / sub / "bin" / "bash.exe"))
    return out


def find_bash(
    env: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    probe: Callable[[str], bool] = is_posix_bash,
    nt: bool | None = None,
) -> str | None:
    """HELIX_GIT_BASH wins and is never silently replaced when it is invalid."""
    env = os.environ if env is None else env
    nt = os.name == "nt" if nt is None else nt
    override = env.get("HELIX_GIT_BASH")
    if override:
        return override if probe(override) else None
    for cand in candidates(env, which, nt):
        if Path(cand).exists() and probe(cand):
            return cand
    return None
