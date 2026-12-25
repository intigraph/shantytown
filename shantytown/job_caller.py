"""Fleet writes refuse when the caller runs inside an ephemeral job.

A read-only job once ran a scratch test of st. The test called the real reaper
with an empty temporary state root, so every ended job's tree on the host looked
like an orphan with no record, and the reaper pushed one tree's commits to a
public repository. Three things let it through, and each shapes this check:

- The test had removed $SHANTY_AGENT, so the environment of the process alone
  proves nothing. The parent processes still carry it.
- The state root was a temporary one, so a job looked up in the root the caller
  names is not found. This check needs no state root to say "job".
- The call was a Python function, not an st command, so the functions refuse
  and not only the command line.

This stops an accident, not a determined job: a job runs as the same Unix user
as the operator and can run `git push` or edit files itself.
"""
from __future__ import annotations

import os
from pathlib import Path

_VARIABLE = b"SHANTY_AGENT="
_MAX_DEPTH = 64


def _ancestry(proc: Path):
    """(command, environment bytes) of this process and each parent, innermost first."""
    pid = os.getpid()
    for _ in range(_MAX_DEPTH):
        try:
            stat = (proc / str(pid) / "stat").read_text(errors="replace")
        except OSError:
            return
        # "pid (command) state ppid ...": the command may itself hold ") ".
        head, _, tail = stat.rpartition(")")
        try:
            environ = (proc / str(pid) / "environ").read_bytes()
        except OSError:
            environ = b""  # another user's process, such as a login shell's parent
        yield head.partition("(")[2], environ
        pid = int(tail.split()[1])
        if pid <= 1:
            return


def current(*, environ=None, proc: Path = Path("/proc")) -> str | None:
    """The ephemeral job this process runs inside, or None.

    A host without /proc answers from the environment only."""
    from .ephemeral import is_ephemeral_name
    name = (os.environ if environ is None else environ).get("SHANTY_AGENT")
    if is_ephemeral_name(name):
        return name
    for command, block in _ancestry(proc):
        # Every pane descends from the tmux server, whose environment is that of
        # whoever started it first. It says nothing about the pane.
        if command.startswith("tmux"):
            return None
        for entry in block.split(b"\0"):
            if entry.startswith(_VARIABLE):
                name = entry[len(_VARIABLE):].decode(errors="replace")
                if is_ephemeral_name(name):
                    return name
    return None


def _ended(root, name: str) -> bool:
    """Has this root's ledger recorded the job's result?

    A job's own report starts its teardown and then the queue drain as children
    of the job. Both run after the result is written, and must keep working. A
    root that does not know the job, or cannot be read, never answers yes."""
    if root is None:
        return False
    from . import ephemeral as eph
    try:
        return bool((eph.read(root, name) or {}).get("result"))
    except (OSError, ValueError, eph.Refused):
        return False


def refusal(root, what: str) -> str:
    """One line saying why this process may not `what`, or ''."""
    name = current()
    if name is None or _ended(root, name):
        return ""
    return f"{name} is a running job and may not {what}; nothing was changed"


def require(root, what: str) -> None:
    if why := refusal(root, what):
        from .ephemeral import Refused
        raise Refused(why)


_SPAWN_WRITES = ("ephemeral", "drain", "recruit", "stop", "release_slot", "clear_apply",
                 "reap", "retry")


def _fleet_write(a) -> str:
    """What this st command would do to the fleet, or ''."""
    if getattr(a, "dry_run", False):
        return ""
    if a.cmd == "spawn":
        for flag in _SPAWN_WRITES:
            if getattr(a, flag, None):
                return "run `st agent spawn --" + flag.replace("_", "-") + "`"
        if getattr(a, "drain_events", None) is not None:
            return "run `st agent spawn --drain-events`"
        if getattr(a, "pool", None) and a.pool != ["status"]:
            return "change the job pool"
    elif a.cmd == "stop":
        # The job's own Stop hook carries out an operator's after-turn stop.
        if a.agent != current():
            return "stop another agent"
    elif a.cmd == "cycle":
        if getattr(a, "agent", None) not in (None, current()):
            return "cycle another agent"
    elif a.cmd == "tend":
        # The timer's own install and removal belong to deployment jobs.
        if not any(getattr(a, flag, None) for flag in ("install", "uninstall", "status", "directives")):
            return "run fleet supervision"
    elif a.cmd == "halt":
        if a.set or a.clear:
            return "change the fleet halt"
    return ""


def command_refusal(a) -> str:
    """Why this st command must not run here, or ''."""
    what = _fleet_write(a)
    return refusal(a.root, what) if what else ""
