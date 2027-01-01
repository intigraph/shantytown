"""Per-agent automatic-feed intent, independent of pane lifecycle and dispatch."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import re
import stat
import time

from .files import write_json_atomic


def _path(root, agent):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", agent):
        raise ValueError("agent must be an identity, not a path")
    return Path(root) / "feed-holds" / (agent + ".json")


def expiry(until):
    """Return a UTC timestamp or an exact closed-item condition."""
    if until.startswith("closed:"):
        identifier = until.removeprefix("closed:")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identifier):
            raise ValueError("closed condition requires an exact item ID")
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", until):
            stamp = datetime.fromisoformat(until).replace(tzinfo=timezone.utc)
        else:
            stamp = datetime.fromisoformat(until.replace("Z", "+00:00"))
            if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
                raise ValueError("expiry must be UTC")
        return stamp.timestamp()
    except (ValueError, OverflowError) as exc:
        raise ValueError("until requires a UTC date/time or closed:<exact-id>") from exc


@contextmanager
def _lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def hold(root, agent, actor, until, note, *, now=None):
    now = time.time() if now is None else now
    deadline = expiry(until)
    if deadline is not None and deadline <= now:
        raise ValueError("feed hold expiry must be in the future")
    if not isinstance(note, str) or not note.strip() or len(note.encode()) > 4096:
        raise ValueError("feed hold requires a nonempty reason of at most 4096 bytes")
    path = _path(root, agent)
    record = dict(schema="st.feed-hold/1", agent=agent, by=actor, at=now,
                  until=until, reason=note.strip())
    with _lock(path):
        if path.is_symlink():
            raise ValueError("feed hold record must not be a symlink")
        write_json_atomic(path, record)
        if json.loads(path.read_text()) != record:
            raise OSError("feed hold read-back unproven; inspect before retrying")
    return record


def clear(root, agent):
    path = _path(root, agent)
    with _lock(path):
        # Once the record is removed a census cannot distinguish an early
        # release from a scheduled expiry, or see a hold between two passes.
        # Only the hold itself controls dispatch. A damaged record must
        # remain clearable even when no release time can be established.
        try:
            record = _read_locked(path, agent)
            deadline = expiry(record["until"])
            released = time.time()
            if deadline is not None:
                released = min(released, deadline)
            if record["at"] <= released:
                from .crew_velocity import write_private_json
                write_private_json(path.with_suffix(".released"),
                                   dict(agent=agent, released=int(released)))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        path.unlink(missing_ok=True)
        if path.exists() or path.is_symlink():
            raise OSError("feed hold clear read-back unproven")


def _closed(root, identifier):
    # Reuse the selected deployment's exact-item read, including the Seeds
    # metadata route. Never hydrate a board or silently choose another backend.
    from . import cli, work_item
    args = cli.build_parser().parse_args(
        ["--root", str(root), "work", "item", "show", identifier])
    item = work_item.command(args, cli._tracker(args))
    if item["id"] != identifier:
        raise ValueError("resume read answered a different item")
    return item["status"] == "closed"


def _read_locked(path, agent):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 32768:
        raise ValueError("invalid feed hold record")
    record = json.loads(path.read_text())
    if (record.get("schema") != "st.feed-hold/1" or record.get("agent") != agent
            or not isinstance(record.get("reason"), str) or not record["reason"].strip()
            or not isinstance(record.get("by"), str)):
        raise ValueError("invalid feed hold record")
    return record


def release_time(root, agent, stamp):
    """Read a timed hold or its actual release without resolving tracker conditions."""
    path = _path(root, agent)
    try:
        path.parent.stat()
    except FileNotFoundError:
        return 0
    with _lock(path):
        try:
            record = _read_locked(path, agent)
        except FileNotFoundError:
            receipt = path.with_suffix(".released")
            try:
                info = receipt.lstat()
            except FileNotFoundError:
                return 0
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
                raise ValueError("invalid release receipt")
            row = json.loads(receipt.read_text())
            when = row["released"]
            if row["agent"] != agent or type(when) is not int or not 0 < when <= stamp:
                raise ValueError("invalid release time")
            return when
        until = expiry(record["until"])
        if (until is None or type(record["at"]) not in (int, float)
                or not 0 < record["at"] < until or record["at"] > stamp):
            raise ValueError("unresolved feed hold")
        return int(until)


def read_record(root, agent):
    """Return the authoritative record, including expired holds, or raise on uncertainty."""
    path = _path(root, agent)
    # Boolean Path predicates suppress access errors on supported Python
    # versions. Only a throwing absence check may release a missing hold.
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    with _lock(path):
        return _read_locked(path, agent)


def reason(root, agent, *, now=None, closed=None):
    if root is None:
        return ""
    try:
        record = read_record(root, agent)
        if record is None:
            return ""
        until = record["until"]
        deadline = expiry(until)
        if deadline is not None:
            if (time.time() if now is None else now) >= deadline:
                return ""
        else:
            try:
                resumed = (closed or (lambda identifier: _closed(root, identifier)))(
                    until.removeprefix("closed:"))
                if resumed is True:
                    return ""
                if resumed is not False:
                    raise ValueError("resume status unavailable")
            except Exception:
                return "feed held (resume condition UNKNOWN; inspect before release)"
        # Expired records remain as provenance. No read can delete a newer hold
        # written concurrently, and an old expiry can never clear a replacement.
        return f"feed held (by {record['by'] or 'operator'}, until {until}): {record['reason']}"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "feed held (record unreadable; inspect before release)"
