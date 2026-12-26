"""Owner pid mapping on Git Bash (ownerpid.sh) and its Python-side counterpart."""

import shutil
import subprocess
from pathlib import Path

import audit
import pytest
import verify

HERE = Path(__file__).parent
SCRIPT = HERE / "ownerpid.sh"
BASH = shutil.which("bash")


def bash(uname_s: str, winpid_file: str, shell_pid: str) -> subprocess.CompletedProcess[str]:
    code = '. "$0"; sandbox_owner_pid "$1" "$2" "$3"'
    return subprocess.run(
        [BASH or "bash", "-c", code, SCRIPT.as_posix(), uname_s, winpid_file, shell_pid],
        capture_output=True,
        text=True,
        check=False,
    )


def bash_usable() -> bool:
    if not BASH or not SCRIPT.exists():
        return False
    probe = subprocess.run([BASH, "-c", 'test -r "$0"', SCRIPT.as_posix()], check=False)
    return probe.returncode == 0


needs_bash = pytest.mark.skipif(not bash_usable(), reason="needs a bash that can read the script")


@pytest.fixture
def winpid(tmp_path):
    def make(content: str | None) -> str:
        path = tmp_path / "winpid"
        if content is not None:
            path.write_text(content)
        return path.as_posix()

    return make


@needs_bash
@pytest.mark.parametrize("uname_s", ["MINGW64_NT-10.0-26200", "MSYS_NT-10.0", "CYGWIN_NT-10.0"])
def test_windows_bash_uses_the_windows_pid(winpid, uname_s):
    done = bash(uname_s, winpid("30524\n"), "1071")
    assert done.returncode == 0 and done.stdout.split() == ["winpid", "30524"]


@needs_bash
@pytest.mark.parametrize(
    "content", [None, "", "\n", "abc", "0", "007", "12 34", "-5", "1.5", "30524x"]
)
def test_windows_bash_fails_closed_when_the_pid_cannot_be_mapped(winpid, content):
    done = bash("MINGW64_NT-10.0", winpid(content), "1071")
    assert done.returncode != 0
    assert done.stdout.strip() == "", "must never fall back to the MSYS pid"


@needs_bash
def test_windows_bash_with_a_missing_proc_file_fails_closed(tmp_path):
    done = bash("MINGW64_NT-10.0", (tmp_path / "does-not-exist").as_posix(), "1071")
    assert done.returncode != 0 and done.stdout.strip() == ""


@needs_bash
@pytest.mark.parametrize("uname_s", ["Linux", "Darwin"])
def test_native_shells_use_their_own_pid_and_ignore_a_winpid_file(winpid, uname_s):
    done = bash(uname_s, winpid("99999"), "4242")
    assert done.returncode == 0 and done.stdout.split() == ["native", "4242"]


@needs_bash
@pytest.mark.parametrize("shell_pid", ["", "0", "abc", "12 3", "-1"])
def test_native_shells_reject_a_bad_pid(winpid, shell_pid):
    assert bash("Linux", winpid(None), shell_pid).returncode != 0


@needs_bash
def test_an_empty_uname_fails_closed(winpid):
    assert bash("", winpid("30524"), "1071").returncode != 0


def test_rehearse_sh_wires_the_mapping_and_the_kind():
    text = (HERE / "rehearse.sh").read_text()
    assert audit.audit_scripts({"rehearse.sh": text}) == []
    assert "ownerpid.sh" in text and "--pid-kind" in text and "sandbox_owner_pid" in text


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"/proc/$$/winpid" "$$")"', '"/proc/$$/winpid" "$$")" || echo "native $$"'),
        ("--pid-kind", "--no-kind"),
        ('. "$HERE/ownerpid.sh"', "true"),
        ("sandbox_owner_pid", "echo"),
    ],
)
def test_script_audit_rejects_a_fallback_to_the_msys_pid(old, new):
    text = (HERE / "rehearse.sh").read_text()
    assert old in text, f"rehearse.sh lost {old!r}"
    assert audit.audit_scripts({"rehearse.sh": text.replace(old, new, 1)})


# ── Python side: the same rule, independent of the shell ──


def test_python_refuses_a_native_pid_kind_on_windows_and_a_winpid_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "local_dir", lambda: tmp_path / ".local")
    monkeypatch.delenv("HELIX_HOLDOUT_UNLOCK", raising=False)
    with pytest.raises(verify.SandboxError, match="Windows pid"):
        verify.cmd_run_acquire(1, False, "native", platform="win32")
    with pytest.raises(verify.SandboxError, match="winpid"):
        verify.cmd_run_acquire(1, False, "winpid", platform="linux")
    with pytest.raises(verify.SandboxError, match="pid kind"):
        verify.cmd_run_acquire(1, False, "whatever", platform="linux")
    assert not (tmp_path / ".local").exists()


def test_the_cli_requires_an_explicit_pid_kind():
    with pytest.raises(SystemExit):
        verify.build_parser().parse_args(["run-acquire", "--owner-pid", "7"])
    args = ["run-acquire", "--owner-pid", "7", "--pid-kind", "winpid"]
    assert verify.build_parser().parse_args(args).pid_kind == "winpid"
