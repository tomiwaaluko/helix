"""The test harness must pick Git Bash on Windows, never the WSL launcher shim."""

from pathlib import Path

import gitbash

WSL_SHIM = r"C:\Windows\System32\bash.exe"


def make_git_for_windows(root: Path) -> tuple[Path, Path]:
    (root / "cmd").mkdir(parents=True)
    (root / "bin").mkdir()
    git, bash = root / "cmd" / "git.exe", root / "bin" / "bash.exe"
    git.write_text("")
    bash.write_text("")
    return git, bash


def test_picks_git_bash_next_to_git_and_ignores_the_wsl_shim_on_path(tmp_path):
    git, bash = make_git_for_windows(tmp_path / "Git")
    which = {"bash": WSL_SHIM, "git": str(git)}.get
    probed = []

    def probe(path: str) -> bool:
        probed.append(path)
        return path == str(bash)

    assert gitbash.find_bash({}, which, probe, nt=True) == str(bash)
    assert WSL_SHIM not in probed, "a bare `bash` name must never be a candidate on Windows"


def test_a_candidate_that_fails_the_probe_is_skipped(tmp_path):
    git, _ = make_git_for_windows(tmp_path / "Git")
    assert gitbash.find_bash({}, {"git": str(git)}.get, lambda p: False, nt=True) is None


def test_explicit_override_wins_and_is_not_silently_replaced(tmp_path):
    git, bash = make_git_for_windows(tmp_path / "Git")
    which = {"git": str(git)}.get
    env = {"HELIX_GIT_BASH": "D:/tools/bash.exe"}
    assert gitbash.find_bash(env, which, lambda p: p == "D:/tools/bash.exe", nt=True) == (
        "D:/tools/bash.exe"
    )
    assert gitbash.find_bash(env, which, lambda p: p == str(bash), nt=True) is None


def test_standard_install_directory_is_a_fallback(tmp_path):
    _, bash = make_git_for_windows(tmp_path / "ProgramFiles" / "Git")
    env = {"ProgramFiles": str(tmp_path / "ProgramFiles")}
    assert gitbash.find_bash(env, {}.get, lambda p: p == str(bash), nt=True) == str(bash)


def test_non_windows_uses_bash_from_path():
    cands = gitbash.candidates({}, {"bash": "/bin/bash"}.get, nt=False)
    assert cands == ["/bin/bash"]


def test_probe_rejects_a_missing_executable():
    assert gitbash.is_posix_bash("/definitely/not/a/bash", nt=True) is False


def test_the_bash_this_host_selects_runs_scripts_or_the_host_has_none():
    found = gitbash.find_bash()
    if found is not None:
        assert gitbash.is_posix_bash(found)
