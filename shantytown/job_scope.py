"""Stop what an ended job left running, using its private scope or exact launch marks.

Killing a job's pane signals the pane's process group. An agent's tool shell runs
each command in a session of its own, so a test runner the agent abandoned is in
another group: it was reparented and kept a CPU busy for half an hour after its
job was gone and its worktree deleted. A pane that is already dead gets no signal
at all, because its pid may belong to somebody else by then.

The cgroup still holds every one of them. The launch records which scope is the
job's, while the pane is the only thing in it, and teardown reads that record. A
process name or working directory never selects a target. If launch explicitly
reported no scope, require both job-specific environment entries instead.
"""
from __future__ import annotations

import errno
import os
import re
import select
import signal
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from . import panemem

#: tmux names a pane's scope with a fresh UUID, so a recorded one is never reused.
_SCOPE = re.compile(r"tmux-spawn-[0-9A-Za-z-]+\.scope")
#: The pane was killed a moment ago; let its own processes finish exiting, so the
#: receipt names what was left behind and not what was already on its way out.
SETTLE_S = 1.0
TERM_WAIT_S = 10.0
KILL_WAIT_S = 2.0
POLL_S = 0.05
#: How long one teardown waits in total for environments it cannot trust yet. A wait for
#: each process kept the job's slot for 20 seconds beside 40 such processes.
ENV_WAIT_S = 0.5
#: PF_FORKNOEXEC in the flags of /proc/PID/stat: forked, and no program started since.
FORKED_NO_EXEC = 0x40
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
    except (OSError, IndexError, UnicodeError):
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
    for attempt in range(3):
        try:
            pids = panemem.scope_pids(path)
            break
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENODEV):
                raise
            # Something was removed during the read. Only a scope that is itself
            # gone is empty; a child group that went says nothing about the rest.
            # exists() also suppresses permission and device errors on Python 3.14.
            try:
                Path(f"/sys/fs/cgroup{path}").stat()
            except FileNotFoundError:
                return []
            if attempt == 2:
                raise
            time.sleep(POLL_S)
    return pids


def _protected(pid: int, protected: set[int]) -> bool:
    """A job can launch teardown from its own scope. Spare both trees even
    when the report takes longer than its wait budget."""
    for _ in range(64):
        if pid in protected:
            return True
        if pid <= 1:
            return False
        stat = Path(f"/proc/{pid}/stat").read_bytes()
        pid = int(stat.rsplit(b") ", 1)[1].split()[1])
    raise ValueError("ancestry too deep")


class _Marks(NamedTuple):
    agent: bytes
    tmpdir: bytes
    pane_id: str | None
    server_pid: str | None
    socket_path: str | None


class _Unsettled(ValueError):
    """A process that execs shows its parent's environment, then none, for some
    milliseconds. Read then, a live process looked like a foreign one: it was left
    running and the receipt said nothing was left. Only one that stays so is unknown."""


class _Pending:
    """The processes whose last read was unsettled, and what is left of the wait for them."""
    def __init__(self):
        self.pids: set[int] = set()
        self.wait_s = ENV_WAIT_S


def _may_be_starting(proc: Path) -> bool:
    """Whether this process may be on its way into its first program.

    Its parent can already be running again by then: vfork and posix_spawn release
    it before the new memory is in place. Only a process that runs or waits for the
    disk can be there. One that sleeps, like a waiting subshell, really has the
    environment of its parent; counting those too made most receipts unknown."""
    fields = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()
    return bool(int(fields[6]) & FORKED_NO_EXEC) and fields[0] in (b"R", b"D")


def _marked(pid: int, marks: _Marks) -> bool:
    proc = Path(f"/proc/{pid}")
    if proc.stat().st_uid != os.getuid():
        return False
    # Before the environment: an exec that ends between the two reads would
    # otherwise pass off the parent's environment as the program's own.
    starting = _may_be_starting(proc)
    env = (proc / "environ").read_bytes()
    if not env:
        raise _Unsettled("empty environment")
    env = env.split(b"\0")
    if marks.agent not in env or marks.tmpdir not in env:
        if starting:
            raise _Unsettled("environment of the parent")
        return False
    # A separately launched pane can inherit both marks. Its own scope or
    # pane identity takes precedence over the environment fallback.
    group = panemem._cgroup_path_of_pid(pid)
    if group is None:
        raise ValueError("unreadable membership")
    if any(_SCOPE.fullmatch(part) for part in group.split("/")):
        return False
    panes = [item for item in env if item.startswith(b"TMUX_PANE=")]
    servers = [item for item in env if item.startswith(b"TMUX=")]
    if (len(panes) != 1 or len(servers) != 1
            or not re.fullmatch(rb"TMUX_PANE=%[0-9]+", panes[0])
            or not isinstance(marks.pane_id, str) or not re.fullmatch(r"%[0-9]+", marks.pane_id)
            or not isinstance(marks.server_pid, str) or not re.fullmatch(r"[1-9][0-9]*", marks.server_pid)
            or not isinstance(marks.socket_path, str) or not re.fullmatch(r"/[^\r\n\0]+", marks.socket_path)):
        raise ValueError("ambiguous pane identity")
    # TMUX ends in the server PID and session index. A socket can contain commas.
    server = re.fullmatch(rb"TMUX=(/[^\r\n]+),([1-9][0-9]*),[0-9]+", servers[0])
    if not server:
        raise ValueError("ambiguous pane identity")
    same_socket = server[1] == os.fsencode(marks.socket_path)
    same_pid = server[2] == marks.server_pid.encode()
    if same_socket != same_pid:
        raise ValueError("inconsistent tmux server identity")
    return same_socket and panes[0] == b"TMUX_PANE=" + marks.pane_id.encode()


def _candidates(path, unknown, pending):
    if isinstance(path, str):
        return _left(path)
    matches = []

    def read(pids):
        pending.pids = set()
        for pid in pids:
            try:
                if _marked(pid, path):
                    matches.append(pid)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except _Unsettled:
                pending.pids.add(pid)
            except (OSError, ValueError, IndexError):
                unknown.add(pid)

    pids = (int(proc.name) for proc in Path("/proc").iterdir() if proc.name.isdecimal())
    read(pid for pid in pids if pid > 1 and pid not in unknown)
    # All of them share one wait. Once it is used up, a later round still reads
    # them again, but no round waits for them.
    while pending.pids and pending.wait_s > 0:
        since = time.monotonic()
        time.sleep(POLL_S)
        read(sorted(pending.pids))
        pending.wait_s -= time.monotonic() - since
    return matches


def _wait_empty(look, seconds: float, interval: float) -> list[int]:
    deadline = time.monotonic() + seconds
    while (left := look()) and time.monotonic() < deadline:
        time.sleep(interval)
    return left


def _describe(pid: int) -> str:
    """Use the kernel executable link. Even a path-like argument can be a secret."""
    try:
        return Path(f"/proc/{pid}/exe").readlink().name[:60] or "?"
    except OSError:
        return "?"


@contextmanager
def _pin(pid: int):
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise OSError("pidfd signalling unavailable")
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        yield None
        return
    try:
        yield fd
    except (FileNotFoundError, ProcessLookupError, ValueError):
        # /proc can disappear between opening the pidfd and reading ancestry
        # or identity. Only the pinned target's exit resolves that uncertainty.
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        events = poller.poll(0)
        if not events or not (events[0][1] & select.POLLIN):
            raise
    finally:
        os.close(fd)


def _signal(pid, path, sig, start, fd, protected) -> bool:
    # A replacement in the very same scope has not had its TERM grace.
    current_start = started(pid)
    if not current_start:
        raise ValueError("unreadable start time")
    if current_start != start:
        return False
    if isinstance(path, str):
        current = panemem._cgroup_path_of_pid(pid)
        if current is None:
            raise ValueError("unreadable membership")
        if current != path:
            return False
    elif not _marked(pid, path):
        return False
    if _protected(pid, protected):
        return False
    try:
        signal.pidfd_send_signal(fd, sig)
    except ProcessLookupError:
        return False
    return True


def stop_left_over(rec: dict, reporter=lambda: None) -> dict:
    """TERM, then KILL, verified leftovers of an ended job and return a receipt.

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
        from .ephemeral import is_ephemeral_name, job_tmpdir
        name = rec.get("name")
        if not (isinstance(entry, dict) and "scope" in entry and entry["scope"] is None
                and isinstance(name, str) and is_ephemeral_name(name)
                and "uid_binding" not in rec and (tmp := job_tmpdir(rec))):
            return dict(receipt, reason=why)
        path = _Marks(b"SHANTY_AGENT=" + name.encode(), b"TMPDIR=" + os.fsencode(tmp),
                      entry.get("pane_id"), entry.get("server_pid"), entry.get("socket_path"))
        receipt.update(selector="environment", scope_reason=why)
    else:
        receipt["scope"], path = entry["scope"], entry["cgroup"]
    seen: dict[int, dict] = {}
    unknown: set[int] = set()
    pending = _Pending()
    term: dict[int, tuple[str, float]] = {}

    # Checking every same-user environment costs more than reading one cgroup.
    interval = POLL_S if isinstance(path, str) else 0.5

    def stop(pid, fd, protected):
        start = started(pid)
        command = _describe(pid)
        if not start or command == "?":
            raise ValueError("unreadable process")
        previous = term.get(pid)
        sig = signal.SIGTERM
        if previous and previous[0] == start:
            if time.monotonic() < previous[1] or seen[pid]["signal"] == "SIGKILL":
                return
            sig = signal.SIGKILL
        if _signal(pid, path, sig, start, fd, protected):
            seen[pid] = {"pid": pid, "command": command, "signal": sig.name}
            if sig == signal.SIGTERM:
                term[pid] = (start, time.monotonic() + TERM_WAIT_S)

    def look(*, send=False):
        protected = {os.getpid()}
        if (who := reporter()) is not None:
            if who["pid"] is None:
                raise ValueError("a report is running and cannot be identified")
            protected.add(who["pid"])
        targets = []
        for pid in _candidates(path, unknown, pending):
            if pid <= 1 or pid in unknown:
                continue
            try:
                with _pin(pid) as fd:
                    if fd is None or _protected(pid, protected):
                        continue
                    if send:
                        stop(pid, fd, protected)
                    targets.append(pid)
            except _Unsettled:
                # It began another exec after it was selected: look again next round.
                targets.append(pid)
            except (OSError, ValueError, IndexError):
                # A missing stat may belong to an ancestor of a live target.
                unknown.add(pid)
        return targets

    left = []
    try:
        left = _wait_empty(look, SETTLE_S, interval)
        deadline = time.monotonic() + TERM_WAIT_S + KILL_WAIT_S
        # A late fork gets its own grace period. If the bounded sweep expires
        # first, record the survivor instead of sending an early KILL.
        while left and time.monotonic() < deadline:
            left = look(send=True)
            if left:
                time.sleep(interval)
        if left:
            left = look()
    except (OSError, ValueError) as error:
        receipt.update(result="unknown", reason=(
            str(error) if isinstance(error, ValueError) else type(error).__name__))
    else:
        receipt["result"] = "still running" if left else "stopped" if seen else "nothing left"
        if left:
            receipt["left"] = left[:MAX_LISTED]
    unknown |= pending.pids
    if unknown:
        receipt.update(result="unknown", unknown=sorted(unknown)[:MAX_LISTED])
        receipt.setdefault("reason", "process identity or signal uncertain")
    receipt.update(count=len(seen), processes=list(seen.values())[:MAX_LISTED],
                   left_count=len(left), unknown_count=len(unknown))
    return receipt
