"""Private Linux child of workspace_access.run. No new session or lock."""
import ctypes
import os
import signal
import subprocess
import sys
import time


def supervise(lock, result, command):
    # Isolate adoption from the CLI and its unrelated children. Linux reparents
    # even a new-session grandchild here before its immediate parent is reaped.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "workspace subreaper unavailable")
    os.set_inheritable(result, False)
    primary = subprocess.run(command, pass_fds=(lock,), check=False)
    # Bound only the tail. Preserve ordinary foreground command duration.
    deadline = time.monotonic() + 5
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG | 0x40000000)  # Linux __WALL
        except ChildProcessError:  # ECHILD is the sole positive completion
            break
        if time.monotonic() >= deadline:
            return 1
        if not pid:
            time.sleep(0.02)
        elif not os.WIFEXITED(status) or os.WEXITSTATUS(status):
            return 1
    if primary.returncode < 0:
        return 1
    # This private pipe never reaches the workspace command. No success
    # inferred from an interpreter exit or an interrupted supervisor.
    os.write(result, bytes([primary.returncode]))
    return 0


if __name__ == "__main__":
    sys.exit(supervise(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]))
