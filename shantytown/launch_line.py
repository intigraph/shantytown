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

import fcntl
import json
import os
import secrets
import time
from contextlib import contextmanager

from .ephemeral import _lock_file, _order, ledger_dir
from .fleet_governor import AdmissionBusy

#: How long one launch waits, in line and for the lock together. Long enough for
#: a full pool of launches to pass one by one, and with the checks before it well
#: inside ephemeral.LAUNCH_GRACE_S, after which the reaper ends the job.
WAIT_S = 300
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

    with _place(root, entry), _lock_file(root, _TURN, line_dir(root)) as front:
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
