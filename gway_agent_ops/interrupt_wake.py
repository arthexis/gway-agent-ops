"""Optional Linux wakeup for atomic replacement of one local turn journal."""
import os
import select
import sys


def arm(path):
    if path is None or sys.platform != "linux":
        return None
    fd = -1
    try:
        import ctypes
        libc = ctypes.CDLL(None)
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            return None
        # IN_MODIFY | IN_ATTRIB | IN_DELETE_SELF | IN_MOVE_SELF | IN_DONT_FOLLOW.
        # Never parse names or trust event contents. Any wake (including
        # overflow/ignored) discards this watch before a locked reread.
        if libc.inotify_add_watch(fd, os.fsencode(path), 0x02000C06) >= 0:
            if fd < 1024:  # same select(2) limit as the stdio transport
                return fd
    except (ImportError, AttributeError, OSError, ValueError):
        pass
    if fd >= 0:
        os.close(fd)
    return None


def changed(fd):
    return fd is not None and bool(select.select([fd], [], [], 0)[0])
