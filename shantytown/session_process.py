"""Which process is a job's session, recorded so that another program can check it.

# arming: library; the launcher in cli.py is the only caller.

A job's record named its workspace and nothing about its process, so a program
that wanted to know "do I run inside this job" could only trust the environment,
which any shell can set. A pid alone is no answer either: the kernel hands a pid
out again. The pid, the start time of that process and the boot it belongs to
name one process and never a second one.

The values are copied from the kernel, never computed from the clock.
docs/ephemeral-agents.md ("The session process") states their format for readers
in other languages; change both together.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

FIELD = "session_process"
_UUID = re.compile(r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


def _linux(pid: int, proc: Path) -> tuple[int, str]:
    # The program name is field 2, in brackets, and may itself hold spaces and
    # brackets. Only the LAST ")" ends it; field 22 is the 20th after that.
    raw = (proc / str(pid) / "stat").read_bytes()
    start = int(raw.rsplit(b")", 1)[1].split()[19])
    return start, (proc / "sys/kernel/random/boot_id").read_text().strip()


def _macos(pid: int, libproc, run) -> tuple[int, str]:
    if libproc is None:
        from .macos_processes import Libproc
        libproc = Libproc()
    # Not kern.boottime: macOS moves that value when the clock is corrected, and
    # a reader would then refuse the right process. The session UUID is fixed.
    result = run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                 capture_output=True, text=True, timeout=5)
    if result.returncode != 0:
        raise OSError("kern.bootsessionuuid is unreadable")
    return libproc.started(pid), result.stdout.strip()


def read(pid, *, platform: str | None = None, proc: Path = Path("/proc"),
         libproc=None, run=subprocess.run) -> dict:
    """{"pid", "start", "boot"} of a running process. Raises when any part is
    unreadable or malformed: a partial answer could match the wrong process."""
    if not str(pid or "").isdecimal() or int(pid) <= 1:
        raise ValueError("the pane's pid is unavailable")
    pid = int(pid)
    if (platform or sys.platform) == "darwin":
        start, boot = _macos(pid, libproc, run)
    else:
        start, boot = _linux(pid, proc)
    if start <= 0 or not _UUID.fullmatch(boot):
        raise ValueError("the kernel's start time or boot id is malformed")
    return {"pid": pid, "start": start, "boot": boot}


def record(root, name: str, panes, session: str) -> None:
    """Name the shell of the job's new pane in its record.

    Raises only CustodyRefused: the record is not proved to be this alert
    launch's own, so the pane's name proves nothing either and the launch ends.

    Called for every pane the launcher makes, before anything is typed into it.
    When the process cannot be read the field is REMOVED, so a relaunch never
    keeps the value of the pane it replaced, and the launch goes on: this is
    evidence for readers, and no check of st rests on it.

    A caller that already holds the ledger lock gets the warning and no write:
    lock() opens the file anew, so taking it twice would wait for ourselves for
    ever and no job would start on this host. The record then stays as it was;
    a value from the replaced pane names a process that is gone."""
    from . import ephemeral as eph
    if not eph.is_ephemeral_name(name):
        return
    try:
        if eph.lock_held(root):
            raise RuntimeError("the caller already holds the ledger lock")
        value, why = None, ""
        try:
            value = read(panes.pane_pid(session))
        except Exception as error:  # noqa: BLE001 -- unreadable is an answer here
            why = f"{type(error).__name__}: {error}"
        with eph.lock(root):
            rec = eph.read(root, name)
            if rec is None or rec.get("state") not in (eph.LAUNCHING, eph.LIVE):
                return
            rec.pop(FIELD, None)
            if value is not None:
                rec[FIELD] = value
            eph.write(root, rec)
    except eph.CustodyRefused:
        raise
    except Exception as error:  # noqa: BLE001 -- must never stop a launch
        why = f"record not written: {type(error).__name__}: {error}"
    if why:
        print(f"  ⚠ {name}: session process NOT recorded: {why}", file=sys.stderr)
