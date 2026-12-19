"""Owner-local observation of orphan workspace writers, never release authority.

A dead or reused PID does not prove descendants have stopped. Record identity
is bound to boot and process start ticks; historical records are never promoted
to proven cleanup. Raw shell/Git writers may never have a record at all.
"""
import os
from pathlib import Path
import re

BOOT = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def process_identity(pid, proc_root=Path("/proc")):
    if type(pid) is not int or pid <= 0:
        raise ValueError("invalid writer PID")
    root=Path(proc_root)
    boot=(root/"sys/kernel/random/boot_id").read_text().strip()
    if not BOOT.fullmatch(boot):
        raise ValueError("invalid boot identity")
    folder=root/str(pid)
    if folder.stat().st_uid != os.getuid():
        raise ValueError("writer owner mismatch")
    raw=(folder/"stat").read_text()
    prefix,sep,fields=raw.rpartition(") ")
    if not sep or not prefix.startswith(str(pid)+" ("):
        raise ValueError("invalid process stat")
    tail=fields.split()
    if len(tail)<20 or not tail[19].isdecimal():
        raise ValueError("invalid process start identity")
    return {"boot_id":boot,"start_ticks":int(tail[19])}


def classify(record, proc_root=Path("/proc")):
    """Sanitized read-only diagnostic; deliberately never clears a writer."""
    identity=record.get("process_identity")
    if (type(identity) is not dict or set(identity)!={"boot_id","start_ticks"}
            or type(identity["boot_id"]) is not str or not BOOT.fullmatch(identity["boot_id"])
            or type(identity["start_ticks"]) is not int or identity["start_ticks"]<0):
        return "legacy_identity_unproven"
    try:
        current=process_identity(record.get("pid"),proc_root)
    except FileNotFoundError:
        return "process_missing_descendants_unproven"
    except (OSError,ValueError):
        return "process_observation_unavailable"
    return ("process_identity_present" if current==identity else
            "process_identity_changed_descendants_unproven")
