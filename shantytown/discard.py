"""Take an ended job's folder away in one step, delete its files in bounded time.

Deleting one job's hundreds of thousands of small files held a whole fleet pass
for 12 minutes, and no crashed crew session was restarted meanwhile. A rename
costs the same for any size, so a teardown renames the folder beside itself and
the files go afterwards, for as long as the caller can spare. What is left is
named by a receipt under `cleanup/discards/`, and a later pass goes on with it.

The caller proves that the folder may go. This module only makes sure that what
it deletes later is that same folder: device and inode are in the receipt, links
are never followed, and a mount inside keeps the folder.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import time

PREFIX = ".st-discard-"
#: Deletion in one fleet pass, after the crew restarts.
PASS_S = 60.0
#: A receipt that was never completed moved nothing. It goes after this long.
PARTIAL_S = 3600

#: Until when finish() may delete. None: to the end, as a lone teardown does.
_UNTIL: ContextVar[float | None] = ContextVar("discard_until", default=None)


class Unfinished(Exception):
    """The time was used up. The rest of the folder is still there."""


@contextmanager
def until(deadline: float):
    """finish() inside stops at `deadline` (time.monotonic) and leaves the rest."""
    outer = _UNTIL.get()
    token = _UNTIL.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _UNTIL.reset(token)


def later():
    """finish() inside deletes nothing: the caller drains when it has the time."""
    return until(float("-inf"))


def _receipts(root) -> Path:
    return Path(root) / "cleanup" / "discards"


def _mounted(path) -> bool:
    from . import job_tmp
    try:
        return job_tmp._has_mount(path)
    except FileNotFoundError:
        if sys.platform.startswith("linux"):
            raise
        return False    # no mountinfo here; empty() still stops at another device


def aside(root, path, *, owner: str, beside=None, identity=None) -> Path:
    """Rename `path` to a hidden name in `beside` (default: its own parent).

    Raises OSError or ValueError with the folder still in its place."""
    path = Path(path)
    path = Path(os.path.realpath(path.parent)) / path.name
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or (
            identity is not None and (info.st_dev, info.st_ino) != tuple(identity)):
        raise ValueError("directory changed")
    if _mounted(path):
        raise ValueError("mount inside")
    token = secrets.token_hex(8)
    dest = Path(os.path.realpath(path.parent if beside is None else beside)) / (PREFIX + token)
    folder = _receipts(root)
    folder.mkdir(parents=True, exist_ok=True)
    receipt, partial = folder / f"{token}.json", folder / f"{token}.partial"
    with partial.open("x") as out:
        # Held until the rename is done: a drain that saw a receipt whose folder is
        # not there yet would drop it, and nothing would name the folder again.
        fcntl.flock(out, fcntl.LOCK_EX)
        json.dump(dict(path=str(dest), source=str(path), owner=owner, at=time.time(),
                       identity=[info.st_dev, info.st_ino]), out)
        out.flush()
        os.fsync(out.fileno())
        os.rename(partial, receipt)
        try:
            os.rename(path, dest)
        except OSError:
            receipt.unlink(missing_ok=True)
            raise
        moved = os.lstat(dest)
        if (moved.st_dev, moved.st_ino) != (info.st_dev, info.st_ino):
            # Something took the name after the look above. It was never ours.
            os.rename(dest, path)
            receipt.unlink(missing_ok=True)
            raise ValueError("directory changed")
    return dest


def empty(fd: int, device: int, deadline: float | None = None) -> int:
    """Remove everything below an open directory; return how many entries went.

    One entry that cannot be removed does not save its siblings: the first error
    is raised at the end."""
    # Module caches contain 0555 directories. Change only an open, owned
    # directory, never a file (possibly hard-linked) or a symlink target.
    info = os.fstat(fd)
    if info.st_dev != device:
        raise ValueError("scratch device changed")
    if info.st_uid == os.getuid() and not info.st_mode & stat.S_IWUSR:
        os.fchmod(fd, stat.S_IMODE(info.st_mode) | stat.S_IWUSR)
    gone, failed = 0, None
    for name in os.listdir(fd):
        if deadline is not None and time.monotonic() >= deadline:
            raise Unfinished
        try:
            if stat.S_ISDIR(os.lstat(name, dir_fd=fd).st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    gone += empty(child, device, deadline)
                finally:
                    os.close(child)
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
            gone += 1
        except FileNotFoundError:
            # A concurrent unlink says nothing about the remaining siblings.
            continue
        except (OSError, ValueError) as error:
            failed = failed or error
    if failed is not None:
        raise failed
    return gone


def _delete(receipt: Path, deadline) -> str:
    """Go on with one folder. '' when another process has it or it is gone."""
    with receipt.open() as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return ""
        if not receipt.exists():
            return ""       # finished by another process since the listing
        row = json.load(held)
        path, source = Path(row["path"]), row["source"]
        if not path.is_absolute() or not path.name.startswith(PREFIX):
            raise ValueError("receipt names a folder that is not a discard")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            receipt.unlink()    # deleted, or the process ended before the rename
            return ""
        try:
            info = os.fstat(fd)
            if [info.st_dev, info.st_ino] != row["identity"]:
                raise ValueError("folder replaced")
            if _mounted(path):
                raise ValueError("mount inside")
            start = time.monotonic()
            try:
                empty(fd, info.st_dev, deadline)
            except Unfinished:
                return f"{row['owner']}: files of {source} not all deleted yet; a later pass goes on"
            os.rmdir(path)
        finally:
            os.close(fd)
        receipt.unlink()
        return f"{row['owner']}: files of {source} deleted in {time.monotonic() - start:.1f}s"


def drain(root, *, deadline: float | None = None, owner: str | None = None) -> list[str]:
    """Delete discarded folders, oldest first, until `deadline`. One line per folder."""
    from . import job_caller
    folder = _receipts(root)
    rows = []
    for receipt in folder.glob("*.json"):
        try:
            row = json.loads(receipt.read_text())
            rows.append((float(row["at"]), receipt, row["owner"]))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError):
            rows.append((0.0, receipt, None))
    rows = [row for row in sorted(rows, key=lambda row: (row[0], row[1].name))
            if owner is None or row[2] == owner]
    if not rows:
        return []
    job_caller.require(root, "delete ended jobs' files", owner=owner)
    out, waiting = [], 0
    for _at, receipt, name in rows:
        if deadline is not None and time.monotonic() >= deadline:
            waiting += 1
            continue
        try:
            line = _delete(receipt, deadline)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            line = f"{name}: discarded folder kept ({error}); receipt {receipt}"
        if line:
            out.append(line)
    if waiting:
        out.append(f"{waiting} discarded folder(s) left to a later pass")
    for partial in folder.glob("*.partial"):
        try:
            if time.time() - partial.stat().st_mtime > PARTIAL_S:
                partial.unlink()
        except OSError:
            pass
    return out


def one_pass(root) -> list[str]:
    """What a fleet pass deletes, whoever's it is."""
    return drain(root, deadline=time.monotonic() + PASS_S)


def finish(root, owner: str) -> list[str]:
    """Delete what was just discarded for `owner`, unless the caller does it later."""
    deadline = _UNTIL.get()
    if deadline is not None and time.monotonic() >= deadline:
        return []
    try:
        return drain(root, deadline=deadline, owner=owner)
    except Exception as error:  # noqa: BLE001 - the folder is away and has its receipt
        return [f"{owner}: discarded files not deleted ({type(error).__name__}: {error})"]
