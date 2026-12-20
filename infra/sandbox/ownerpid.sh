# Sourced by rehearse.sh. Maps the running shell to the pid the Python side can look up.
#
#   sandbox_owner_pid UNAME_S WINPID_FILE SHELL_PID
#
# prints "<kind> <pid>" and returns 0, or prints nothing and returns non-zero.
# On Git Bash / MSYS / Cygwin `$$` is an MSYS pid that Windows does not know, so the
# Windows pid must come from /proc/$$/winpid; if that cannot be read as a plain positive
# number there is no fallback, because acting on the wrong pid could let `--down` clean up
# a live run. Anywhere else the shell's own pid is the real pid.
sandbox_owner_pid() {
  local uname_s="$1" winpid_file="$2" shell_pid="$3" winpid
  case "$uname_s" in
    MINGW* | MSYS* | CYGWIN*)
      if ! winpid="$(cat "$winpid_file" 2>/dev/null)"; then
        echo "cannot read $winpid_file: no Windows pid for this shell" >&2
        return 1
      fi
      case "$winpid" in
        '' | 0* | *[!0-9]*)
          echo "unusable Windows pid in $winpid_file" >&2
          return 1
          ;;
      esac
      echo "winpid $winpid"
      ;;
    '')
      echo "cannot tell which OS this shell runs on" >&2
      return 1
      ;;
    *)
      case "$shell_pid" in
        '' | 0* | *[!0-9]*)
          echo "unusable shell pid" >&2
          return 1
          ;;
      esac
      echo "native $shell_pid"
      ;;
  esac
}
