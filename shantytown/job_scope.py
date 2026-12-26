"""Stop what an ended job left running, in that job's own systemd scope only.

Killing a job's pane signals the pane's process group. An agent's tool shell runs
each command in a session of its own, so a test runner the agent abandoned is in
another group: it was reparented and kept a CPU busy for half an hour after its
job was gone and its worktree deleted. A pane that is already dead gets no signal
at all, because its pid may belong to somebody else by then.

The cgroup still holds every one of them. The launch records which scope is the
job's, while the pane is the only thing in it, and teardown reads that record. A
process name, a working directory or an environment never selects a target.
"""
from __future__ import annotations

import errno
import os
import re
import signal
import time
from pathlib import Path

from . import panemem

#: tmux names a pane's scope with a fresh UUID, so a recorded one is never reused.
_SCOPE = re.compile(r"tmux-spawn-[0-9A-Za-z-]+\.scope")
#: The pane was killed a moment ago; let its own processes finish exiting, so the
#: receipt names what was left behind and not what was already on its way out.
SETTLE_S = 1.0
TERM_WAIT_S = 5.0
KILL_WAIT_S = 2.0
POLL_S = 0.05
#: The ledger record is read on every scan. A fork storm must not bloat it.
MAX_LISTED = 40


def observe(pane_pid) -> dict:
    """The scope a new job's pane has to itself, or why there is none to record."""
    if not pane_pid:
        return {"scope": None, "reason": "no pane pid"}
    scope, why = panemem.resolve_pane_scope(pane_pid)
    if not scope:
        return {"scope": None, "reason": why}
    path = panemem._cgroup_path_of_pid(pane_pid)
    entry = {"scope": scope, "cgroup": path}
    if why := _invalid(entry):
        return {"scope": None, "reason": why}
    return entry


def started(pid: int) -> str:
    """When the kernel started this pid, or "" when it cannot say. With the pid it
    names one process: a pid alone may belong to another one by now."""
    try:
        # The program name can contain spaces and parentheses; count after it.
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


def _invalid(entry) -> str:
    """Why this record does not name one private pane scope, or ""."""
    if not isinstance(entry, dict) or not entry.get("scope"):
        reason = entry.get("reason") if isinstance(entry, dict) else None
        return "no scope recorded at launch" + (f": {reason}" if reason else "")
    scope, path = entry["scope"], entry.get("cgroup")
    if not isinstance(scope, str) or not _SCOPE.fullmatch(scope):
        return "recorded scope is not a private pane scope"
    if (not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/")
            or path.rsplit("/", 1)[1] != scope or not panemem._under_user_manager(path)):
        return "recorded cgroup path does not name that scope"
    return ""


def _left(path: str) -> list[int]:
    """Pids in the scope, without this process and its children: a job that
    reports starts its own teardown, so the teardown runs in the job's scope."""
    for attempt in range(3):
        try:
            pids = panemem.scope_pids(path)
            break
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENODEV):
                raise
            # Something was removed during the read. Only a scope that is itself
            # gone is empty; a child group that went says nothing about the rest.
            if not Path(f"/sys/fs/cgroup{path}").exists():
                return []
            if attempt == 2:
                raise
            time.sleep(POLL_S)
    return [pid for pid in pids if not panemem._is_descendant(pid, os.getpid())]


def _without(pids: list[int], reporter) -> list[int]:
    """`pids` without the process that still reports the job, and its children."""
    if (who := reporter()) is None:
        return pids
    if who["pid"] is None:
        raise ValueError("a report is running and cannot be identified")
    return [pid for pid in pids if not panemem._is_descendant(pid, who["pid"])]


def _wait_empty(look, seconds: float) -> list[int]:
    deadline = time.monotonic() + seconds
    while (left := look()) and time.monotonic() < deadline:
        time.sleep(POLL_S)
    return left


def _describe(pid: int) -> str:
    """The program, and its script if the first argument is a path. Any other
    argument can carry a secret and stays out of the ledger."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return "?"
    name = argv[0].rsplit("/", 1)[-1][:60] or "?"
    script = argv[1] if len(argv) > 1 else ""
    if re.fullmatch(r"[\w./+-]{1,160}", script) and "/" in script and not script.startswith("-"):
        name += " " + script
    return name


def _signal(pid: int, path: str, sig: int) -> bool:
    """Signal `pid` only while it is in the scope. The pidfd pins the process
    before the check, so a pid reused in between cannot receive the signal."""
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return False
    try:
        if panemem._cgroup_path_of_pid(pid) != path:
            return False
        signal.pidfd_send_signal(fd, sig)
        return True
    except OSError:          # gone, or another user's process: read-back decides
        return False
    finally:
        os.close(fd)


def stop_left_over(rec: dict, reporter=lambda: None) -> dict:
    """TERM, then KILL, what is left in an ended job's recorded scope -> receipt.

    Only a job that is being torn down with a stored result has ended. Anything
    else may still be running, or be about to be launched again: not touched.

    `reporter()` names the process that still reports this job, if there is one.
    It is asked again before every round, and it is never signalled."""
    from .ephemeral import ENDING
    receipt = {"at": time.time(), "result": "not touched"}
    result = rec.get("result")
    if rec.get("state") != ENDING or not isinstance(result, dict) or not result.get("verdict"):
        return dict(receipt, reason="job end not proven: no stored result")
    # An attended apply can outlive its pane. Its outcome is unknown until it says
    # so itself, and stopping it here would leave a deployment half applied.
    if (rec.get("apply_run") or {}).get("state") == "running":
        return dict(receipt, reason="an attended apply has not finished")
    entry = rec.get("process_scope")
    if why := _invalid(entry):
        return dict(receipt, reason=why)
    receipt["scope"], path = entry["scope"], entry["cgroup"]
    seen: dict[int, dict] = {}

    def look():
        return _without(_left(path), reporter)
    try:
        left = _wait_empty(look, SETTLE_S)
        if not left:
            return dict(receipt, result="nothing left")
        for sig, wait in ((signal.SIGTERM, TERM_WAIT_S), (signal.SIGKILL, KILL_WAIT_S)):
            deadline = time.monotonic() + wait
            told = set()
            # Look again after each round: a process can fork between the
            # listing and the signal, and the child is as left over as it is.
            while left and time.monotonic() < deadline:
                for pid in left:
                    if pid in told:
                        continue
                    what = seen.get(pid) or {"pid": pid, "command": _describe(pid)}
                    if _signal(pid, path, sig):
                        seen[pid] = dict(what, signal=sig.name)
                        told.add(pid)
                time.sleep(POLL_S)
                left = look()
    except (OSError, ValueError) as error:
        receipt.update(result="unknown", reason=(
            str(error) if isinstance(error, ValueError) else type(error).__name__))
    else:
        receipt["result"] = "still running" if left else "stopped"
        if left:
            receipt["left"] = left[:MAX_LISTED]
    receipt.update(count=len(seen), processes=list(seen.values())[:MAX_LISTED])
    return receipt
