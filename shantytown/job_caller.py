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

from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import sys

_VARIABLE = b"SHANTY_AGENT="
_MAX_DEPTH = 64


def _ancestry(proc: Path):
    """(pid, command, environment bytes) of this process and each parent, innermost
    first. The bytes are None where this user may not read them."""
    pid = os.getpid()
    for _ in range(_MAX_DEPTH):
        try:
            stat = (proc / str(pid) / "stat").read_text(errors="replace")
        except OSError:
            if pid != os.getpid():      # a host without /proc fails on the first one
                yield pid, "", None
            return
        # "pid (command) state ppid ...": the command may itself hold ") ".
        head, _, tail = stat.rpartition(")")
        try:
            environ = (proc / str(pid) / "environ").read_bytes()
        except OSError:
            environ = None  # another user's process, such as a login shell's parent
        yield pid, head.partition("(")[2], environ
        pid = int(tail.split()[1])
        if pid <= 1:
            return


def _search(proc: Path) -> tuple[list[str], str]:
    """(the jobs named by this process and its parents, innermost first; the first
    parent that could not be read)."""
    from .ephemeral import is_ephemeral_name
    jobs, unread = [], ""
    for pid, command, block in _ancestry(proc):
        # Every pane descends from the tmux server, and every timer from the
        # user's service manager. Their environment is that of whoever started
        # them first and says nothing about the pane or the service.
        if command.startswith("tmux") or command == "systemd":
            break
        if block is None:
            unread = unread or f"{pid} ({command or 'gone'})"
            continue
        for entry in block.split(b"\0"):
            if entry.startswith(_VARIABLE):
                name = entry[len(_VARIABLE):].decode(errors="replace")
                if is_ephemeral_name(name):
                    jobs.append(name)
    return jobs, unread


def current(*, root=None, environ=None, proc: Path = Path("/proc")) -> str | None:
    """The ephemeral job this process runs inside, or None.

    The outermost parent decides, not the variable of this process: a script in a
    running job that set it to a finished job was taken for the finished one, and
    a finished job may end itself. With a root, a job without a result there goes
    before one that has it, so no name hides a job that still runs.

    A host without /proc answers from the environment only."""
    from .ephemeral import is_ephemeral_name
    own = (os.environ if environ is None else environ).get("SHANTY_AGENT")
    jobs = ([own] if is_ephemeral_name(own) else []) + _search(proc)[0]
    outermost_first = list(dict.fromkeys(reversed(jobs)))
    return next((job for job in outermost_first if not _ended(root, job)),
                outermost_first[0] if outermost_first else None)


def unread_parent(*, proc: Path = Path("/proc")) -> str:
    """The parent process that may have been a job for all st can tell, or ''."""
    return _search(proc)[1]


def _ended(root, name: str) -> bool:
    """Has this root's ledger recorded the job's result?

    A job's own report starts its teardown and then the queue drain as children
    of the job. Both run after the result is written, and must keep working. A
    root that does not know the job, or cannot be read, never answers yes."""
    if root is None:
        return False
    from . import ephemeral as eph
    try:
        rec = eph.read(root, name)
        return isinstance(rec, dict) and bool(rec.get("result"))
    except (OSError, ValueError, eph.Refused):
        return False


_said_unread = False


# An environment flag would also admit the next job. A fork copies even a
# ContextVar, so bind the drain to its process as well as its state root.
_drain = ContextVar("queue_drain", default=None)


@contextmanager
def queue_drain(root):
    token = _drain.set((os.getpid(), Path(root).resolve()))
    try:
        yield
    finally:
        _drain.reset(token)


def _owns_trees(root, name, trees) -> bool:
    """The owner argument alone says nothing about the checkout Git will push."""
    from . import ephemeral as eph
    try:
        rec = eph.read(root, name)
        if not isinstance(rec, dict) or rec.get("name") != name or not rec.get("result"):
            return False
        recorded = set()
        for path in map(Path, eph._ended_trees(rec)):
            # Resolving a replaced checkout would grant ownership of its target.
            if path.is_symlink():
                return False
            recorded.add(path.resolve(strict=True))
        return bool(recorded) and all(Path(p).resolve(strict=True) in recorded for p in trees)
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError, eph.Refused):
        return False


def refusal(root, what: str, *, owner=None, trees=None, drain_command=False) -> str:
    """Only a recorded job's own ending and the queue drain may write for it."""
    global _said_unread
    name = current(root=root)
    if name is None:
        # Allowed: a login over ssh and a cron job always have such a parent, so
        # refusing here would stop the crew. Said once, so it is not a silent guess.
        if not _said_unread and (parent := unread_parent()):
            _said_unread = True
            print(f"  note: parent process {parent} could not be read, so st cannot tell "
                  "whether a job started this; continuing", file=sys.stderr)
        return ""
    ended = _ended(root, name)
    if ended:
        if drain_command or _drain.get() == (os.getpid(), Path(root).resolve()):
            return ""
        if name == owner and (trees is None or _owns_trees(root, name, trees)):
            return ""
    return f"{name} is {'an ended' if ended else 'a running'} job and may not {what}; nothing was changed"


def require(root, what: str, *, owner=None) -> None:
    if why := refusal(root, what, owner=owner):
        from .ephemeral import Refused
        raise Refused(why)


def drain_refusal(root, *, source=None) -> str:
    """refusal() for a queue drain, which also leaves its line in the drain log:
    a drain runs detached, so what it prints is lost."""
    why = refusal(root, "drain the job queue", owner=source)
    if why:
        from . import drain_log
        drain_log.refused(root, why)
    return why


# --- the commands -------------------------------------------------------------
#
# Every st command is in one of the two tables below. A test walks the parser and
# fails on a command that is in neither, and on one called harmless whose handler
# reaches a stop, a start or a removal. `st agent harness X Y --now` had stopped
# other agents past this check because nothing asked the question of it.

SPAWN_REFUSED = ("ephemeral", "drain", "recruit", "drain_events", "pool", "stop",
                 "release_slot", "clear_apply", "deliver_result", "retry", "requeue", "reap")
#: Reads, and what a job of some kind runs as its own work.
SPAWN_ALLOWED = ("list", "undelivered_results", "startup_failures", "draft_jobs", "live_jobs", "report", "publish",
                 "read", "approve_workflow", "close_superseded", "merge", "recruitment_request",
                 "recruitment_prepare", "agent_types", "run_apply")


def _spawn(a) -> str:
    for mode in SPAWN_REFUSED:
        value = getattr(a, mode, None)
        if value is None or value is False or mode == "pool" and value == ["status"]:
            continue
        return "change the job pool" if mode == "pool" else (
            "run `st agent spawn --" + mode.replace("_", "-") + "`")
    return ""


def _when(what: str, *flags: str):
    """`what`, when one of these flags is given; without flags always."""
    return lambda a: what if not flags or any(getattr(a, f, None) for f in flags) else ""


def _unless(what: str, *flags: str):
    return lambda a: "" if any(getattr(a, f, None) for f in flags) else what


def _to_another(what: str, *flags: str):
    """`what`, with the agent in place of {}, unless that is the running job itself
    or none is named. An ended job may not do it to itself either: `st agent stop`
    with its own name is `st agent spawn --stop` by another spelling.

    A command that names nobody is about the agent in the environment, and a
    scratch test may have put a crew member there."""
    asked = _when(what, *flags)

    def check(a) -> str:
        job = current(root=a.root)
        if job and _ended(a.root, job):
            return asked(a).format("an agent")
        agent = getattr(a, "agent", None) or os.environ.get("SHANTY_AGENT") or None
        return "" if agent in (None, job) else asked(a).format("another agent")
    return check


def _cycle(a) -> str:
    """Another agent's cycle, and the preview of a request for the job's own."""
    return _to_another("cycle {}")(a) or (
        "preview a cycle request" if getattr(a, "self_", False) and getattr(a, "dry_run", False) else "")


#: `tend` acts on one flag and ignores the others, so `--uninstall --status` ran
#: the uninstaller past a check that was content with --status.
TEND_REFUSED = ("retire", "unretire", "uninstall", "reauth", "loop")
#: Installing the timer belongs to deployment jobs. The others read.
TEND_ALLOWED = ("install", "status", "directives")


def _tend(a) -> str:
    refused = any(getattr(a, f, None) for f in TEND_REFUSED)
    if not refused and any(getattr(a, f, None) for f in TEND_ALLOWED):
        return ""
    return "run or remove fleet supervision"


#: Commands that can stop, start or remove what is not the caller's -> what the
#: given arguments would do, or ''. A preview (_previews) is never refused.
FLEET_WRITES = {
    "spawn": _spawn,
    # A running job's own Stop hook carries out an operator's after-turn stop.
    "stop": _to_another("stop {}"),
    "cycle": _cycle,
    "harness": _when("restart an agent", "now"),
    "account": _when("restart an agent", "now"),
    "new": _when("start an agent"),
    "start": _when("start the crew"),
    "attach": _unless("start an agent", "no_start"),
    "answer": _to_another("answer for {}"),
    "input": _to_another("clear the input of {}", "clear", "dismiss"),
    "failure": _when("clear an agent's failure hold", "clear"),
    "hold-feed": _unless("change an agent's work feed", "status"),
    "tend": _tend,
    "halt": _when("change the fleet halt", "set", "clear"),
    "hold": _when("change a fleet hold", "set", "clear", "enable_detection",
                  "disable_detection", "slowdown"),
    **{f"window {step}": _when("run a maintenance window")
       for step in ("plan", "drain", "clear", "release", "abort")},
    "watch": _unless("restart the administrator of another host", "no_repair"),
    "init": _when("replace the fleet's configuration", "force"),
    "reclaim-builds": _when("remove build output", "apply"),
    "worktree": _when("remove a worktree", "gc"),
    "hooks unregister": _when("remove a hook bundle"),
    # A scheduled job may be any command, and it runs past the check on st's own.
    "jobs run": _when("run a scheduled job of the fleet"),
}

#: Why the check does not apply -> the commands.
NOT_FLEET_WRITES = {
    "reads only": (
        "crew", "prime", "anchor", "help", "log", "stats", "history", "ask", "context",
        "dashboard", "hygiene", "roles", "roles show", "hooks list", "hooks check", "jobs",
        "jobs list", "jobs check", "jobs history", "remote list", "grant show", "grant stats",
        "grant replay"),
    "writes work items, messages or its own records": (
        "item", "recheck", "repool", "defer", "task", "go", "sling", "inbox", "directive",
        "memory", "cost", "triage", "dream", "advise", "subscribe", "grant assign",
        "grant clear"),
    "publishes a branch, behind its own gates": ("push", "pr"),
    "changes a setting or installs a tool, and stops nothing": (
        "provision", "doctor", "hooks register", "hooks apply", "jobs new", "jobs declare",
        "roles set", "roles band", "roles sync", "remote pair"),
    "ends the calling job itself": ("haul",),
}

_SUBCOMMAND = {"window": "window_action", "hooks": "hooks_cmd", "jobs": "jobs_sub",
               "roles": "roles_sub", "remote": "remote_action", "grant": "grant_action"}


def _previews(a) -> bool:
    """Is this a --dry-run that a job may run?

    Not for a cycle with --serve-request, which performed the recorded cycle with
    the flag given, nor with --self, whose preview is for the crew (_cycle)."""
    return bool(getattr(a, "dry_run", False)) and not (
        a.cmd == "cycle" and (getattr(a, "serve_request", False) or getattr(a, "self_", False)))


def _fleet_write(a) -> str:
    """What this st command would do to the fleet, or ''."""
    if _previews(a):
        return ""
    step = getattr(a, _SUBCOMMAND.get(a.cmd, ""), None)
    check = FLEET_WRITES.get(f"{a.cmd} {step}" if step else a.cmd)
    return check(a) if check else ""


def command_refusal(a) -> str:
    """Why this st command must not run here, or ''."""
    what = _fleet_write(a)
    # An ending starts no st command but a drain. Any other command from an ended
    # job is a leftover shell or a borrowed name. All of `spawn` was admitted here
    # once, so a detached shell of an ended job could stop or start other jobs.
    drain = a.cmd == "spawn" and a.drain
    why = refusal(a.root, what, drain_command=drain) if what else ""
    if why and drain:
        from . import drain_log
        drain_log.refused(a.root, why)
    return why
