"""Keep a broken startup composer from consuming a host's pending queue."""
from contextlib import contextmanager
import fcntl
import json
import re

from .files import write_json_atomic


def _path(root):
    from .ephemeral import ledger_dir
    return ledger_dir(root) / "queue-startup.json"


def _counts(root):
    try:
        counts = json.loads(_path(root).read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(counts, dict) or any(type(n) is not int or n not in (1, 2)
                                          for n in counts.values()):
        raise ValueError("invalid queue startup holds")
    return counts


def held(root):
    return {h for h, n in _counts(root).items() if n == 2}


@contextmanager
def reserve(root, harness):
    """Under the ledger lock, fence the actual lane until its launch returns.

    A claim disappears before delivery and another drain can run even during
    teardown. Never wait for the launcher here: it needs the ledger lock too.
    """
    from .ephemeral import _lock_file
    with _lock_file(root, f".queue-startup-{harness}.lock") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield harness not in held(root)


def composer_refused(why):
    # Only positive refusals before Enter. A missing receipt after Enter
    # cannot tell us whether the job started.
    return why in (
        "startup composer is not confirmed empty; nothing typed",
        "startup composer not ready after 60s; nothing typed",
        "no composer on screen; nothing typed",
        "the composer already holds text st did not put there; refused: nothing typed, Enter withheld",
        "startup delivery failed (PaneSubmissionUnverified: UNVERIFIED: typed Codex input not observed before initial submission)",
    ) or why.startswith("the composer holds text that is not the job's; Enter withheld") or bool(
        re.fullmatch(r"the job never showed in the composer \(\w+\); Enter withheld", why)
        or re.fullmatch(r"startup delivery failed \(PaneSubmissionUnverified: UNVERIFIED: "
                        r"empty composer in \S+ not confirmed; nothing added\)", why))


def record(root, harness, *, queued, delivered, failure):
    """Return true only to the launcher that opens a new hold."""
    from .ephemeral import lock
    if not queued and not delivered:
        return False
    with lock(root):
        counts = _counts(root)
        before = counts.get(harness, 0)
        if delivered:
            after = 0
        elif before == 2:
            return False
        else:
            after = before + 1 if composer_refused(failure) else 0
        if before != after:
            if after:
                counts[harness] = after
            else:
                counts.pop(harness)
            write_json_atomic(_path(root), counts)
        return after == 2
