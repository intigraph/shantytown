"""One line for job launches that wait for account admission.

# arming: library -- cli._launch_admission_lock is the only caller.

Account admission is one lock. Launches that met it held raced for it: each one
polled for ten seconds, whichever polled at the right moment won, and the others
gave up, deleted their reservation and did all their checks again in the next
drain. A P0 job lost that race for 23 minutes while later P2 jobs won it.

Here the launches of this host wait in the queue's own order, and only the first
of them asks for the lock. The wait is bounded. Every place in the line is a file
its launcher keeps locked, so the kernel gives it up however that process ends.

The order is per host. Two hosts that share an admission owner each send their
first launch, and the owner's lock takes them as they come.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import signal
import sys
import threading
import time
from contextlib import contextmanager, suppress
from subprocess import PIPE, Popen

from .ephemeral import _lock_file, _order, ledger_dir
from .fleet_governor import AdmissionBusy

#: How long one launch waits, in line and for the lock together. Long enough for
#: a full pool of launches to pass one by one, and with the checks before it well
#: inside ephemeral.LAUNCH_GRACE_S, after which the reaper ends the job.
WAIT_S = 300
# Allow the full wait, a final busy attempt and a remote admission hold
# (120s). A normal admission timeout must still get to requeue its ticket.
HANG_S = 480
#: How long an expired launcher offers its own diagnostic before it exits anyway.
REPORT_S = 1
POLL_S = 0.1
_TURN = "turn.lock"
_PLACE = "place-"


def line_dir(root):
    """The line's own directory. Every waiting launch lists it ten times a second,
    and the ledger directory beside it holds thousands of job records."""
    return ledger_dir(root) / "launch-line"


def _key(entry):
    try:
        return (0, _order(entry))
    except (KeyError, TypeError, AttributeError):
        return (1, ())          # unreadable: it must not hold up a readable one


def waiting(root) -> list[dict]:
    """The launches in line, first one first. Drops places whose launcher died."""
    out = []
    for path in line_dir(root).glob(_PLACE + "*.lock"):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            continue
        with os.fdopen(fd) as stream:
            text = stream.read()
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                try:
                    out.append(json.loads(text))
                except ValueError:
                    pass        # locked, not written yet: it is not in line yet
                continue
            # The text is written under the lock, so text without a lock is a
            # launcher that is gone. An empty file may be one that just arrived.
            if text:
                path.unlink(missing_ok=True)
    return sorted((e for e in out if isinstance(e, dict)), key=_key)


@contextmanager
def _place(root, entry):
    name = f"{_PLACE}{secrets.token_hex(16)}.lock"
    with _lock_file(root, name, line_dir(root)) as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            json.dump(entry, stream)
            stream.flush()
            yield
        finally:
            (line_dir(root) / name).unlink(missing_ok=True)


# A stopped launcher cannot run a timer. Give a separate interpreter only
# a handle to this process and a cancellation pipe, never its lock descriptors.
# A recycled PID or a stale place file cannot authorize killing a successor.
_WATCH = """
import os, select, signal, sys
fd, seconds, pid = map(int, sys.argv[1:])
poll = select.poll()
poll.register(0, select.POLLIN)
poll.register(fd, select.POLLIN)
if not poll.poll(seconds * 1000):
    try:
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    except ProcessLookupError:
        pass
    else:
        print(f"launch line: hung launcher pid={pid} exceeded {seconds}s", file=sys.stderr)
"""


def _launcher_handle(pid):
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return None
    try:
        return os.pidfd_open(pid)
    except OSError as exc:
        # Python may have been built against a newer kernel than this host runs.
        if exc.errno != errno.ENOSYS:
            raise
        return None


@contextmanager
def _bounded_launch():
    pid = os.getpid()
    fd = _launcher_handle(pid)
    if fd is not None:
        try:
            # Its own session: Ctrl-Z stops the launcher's whole group, and a guard
            # in that group stopped with it and left the line blocked for ever.
            guard = Popen([sys.executable, "-I", "-S", "-c", _WATCH,
                           str(fd), str(HANG_S), str(pid)], stdin=PIPE, pass_fds=(fd,),
                          start_new_session=True)
        finally:
            os.close(fd)
        with guard:
            try:
                yield
            finally:
                guard.stdin.close()
        return

    # Without a stable process handle only the launcher itself can safely
    # enforce the limit. A stopped process must resume for this timer to run.
    def report():
        with suppress(OSError):
            os.write(2, f"launch line: hung launcher pid={pid} exceeded {HANG_S}s\n".encode())

    # The write gets its own thread: a full stderr pipe that nobody drains blocks
    # it for ever, and the launcher then kept both locks past its limit.
    def expired():
        try:
            writer = threading.Thread(target=report, daemon=True)
            writer.start()
            writer.join(REPORT_S)
        finally:
            os._exit(1)

    timer = threading.Timer(HANG_S, expired)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()


@contextmanager
def turn(root, entry: dict, deadline: float, *, say=lambda ahead: None):
    """Hold the front of the line. `entry` is a ticket, or the same fields for a
    start by hand. `say` hears once how many launches are ahead, if any are."""
    entry = {k: entry.get(k) for k in ("id", "priority", "rank", "submission_retry",
                                       "enqueued_at")}
    mine, said = _key(entry), False

    def more_urgent():
        # Strictly: two launches with the same key must never both step back.
        return [e for e in waiting(root) if _key(e) < mine]

    with _bounded_launch(), _place(root, entry), _lock_file(root, _TURN, line_dir(root)) as front:
        while True:
            ahead = more_urgent()
            if not ahead:
                try:
                    fcntl.flock(front, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass        # someone took the front before this one arrived
                else:
                    # A launch paused between the look and the lock used to pass
                    # a more urgent one that joined the line in the meantime.
                    ahead = more_urgent()
                    if not ahead:
                        break
                    fcntl.flock(front, fcntl.LOCK_UN)
            if not said:
                said = True
                say(len(ahead) or 1)
            if time.monotonic() >= deadline:
                raise AdmissionBusy(f"account admission busy: {len(ahead) or 1} launch(es) "
                                    "still ahead; retry after the current launch")
            time.sleep(POLL_S)
        try:
            yield
        finally:
            fcntl.flock(front, fcntl.LOCK_UN)
