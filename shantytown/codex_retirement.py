"""Retire only runtime homes created for a specific, reported Codex launch."""
import ctypes
import fcntl
import math
import os
import random
import secrets
import shutil
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from . import ephemeral as eph, ephemeral_codex_retention as retention
from .codex_daemon import runtime_home

BATCH = 24
BUDGET_S = 5
MAX_ENTRIES = 4096


def warning(percent):
    path = runtime_home("probe").parents[2]
    try:
        usage = shutil.disk_usage(path)
        if not 0 <= usage.used <= usage.total or usage.total <= 0:
            raise ValueError
    except (OSError, ValueError):
        return f"Codex runtime filesystem {path} usage UNKNOWN"
    if usage.used * 100 >= usage.total * percent:
        return (f"Codex runtime filesystem {path} {usage.used / usage.total:.1%} used "
                f"({usage.used}/{usage.total} bytes, threshold {percent}%)")


@contextmanager
def _directory(path, parent=None, *, create=False):
    if create:
        try:
            os.mkdir(path, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("unsafe directory")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _parent(home, *, create=False):
    base = home.parents[2]
    if not base.is_absolute() or base.resolve(strict=True) != base:
        raise ValueError("ambiguous runtime root")
    with _directory(base) as runtime:
        with _directory("shantytown", runtime, create=create) as state:
            with _directory("codex", state, create=create) as parent:
                # Reservation and retirement share this inode even across ledgers.
                fcntl.flock(parent, fcntl.LOCK_EX)
                yield parent


def reserve(rec):
    """Never adopt a pre-existing directory, even if its name looks right."""
    if sys.platform != "linux" or "uid_binding" in rec or not os.environ.get("XDG_RUNTIME_DIR"):
        return
    home = runtime_home(rec["name"])
    try:
        with _parent(home, create=True) as parent:
            os.mkdir(home.name, mode=0o700, dir_fd=parent)
            with _directory(home.name, parent) as fd:
                info = os.fstat(fd)
                # tmpfs can reuse an inode after reboot.
                token = secrets.token_hex(16)
                os.mkdir(".launch-" + token, mode=0o700, dir_fd=fd)
                rec["runtime_home"] = [str(home), info.st_dev, info.st_ino, token]
    except (OSError, ValueError, RuntimeError):
        return  # No ownership proof, no future retirement.


def _mount(fd):
    # A bind mount of durable data can have the same device as its parent.
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("mount unknown")


def _identity(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns


def _attached(fd, path):
    # A directory descriptor remains writable after a rename out of the tree.
    if os.readlink(f"/proc/self/fd/{fd}") != str(path):
        raise ValueError("runtime directory moved")


def _walk(fd, path, mount, deadline, inventory, depth=0):
    _attached(fd, path)
    if depth > 32 or _mount(fd) != mount:
        raise ValueError("unexpected runtime tree")
    with os.scandir(fd) as entries:
        for entry in entries:
            if len(inventory) >= MAX_ENTRIES or time.monotonic() >= deadline:
                raise ValueError("runtime sweep budget exhausted")
            info = entry.stat(follow_symlinks=False)
            if depth == 0 and entry.name == "sessions" and not stat.S_ISLNK(info.st_mode):
                raise ValueError("local sessions")
            child_path = path / entry.name
            inventory[child_path] = _identity(info)
            if stat.S_ISDIR(info.st_mode):
                with _directory(entry.name, fd) as child:
                    if _identity(os.fstat(child)) != inventory[child_path]:
                        raise ValueError("runtime directory replaced")
                    _walk(child, child_path, mount, deadline, inventory, depth + 1)
    _attached(fd, path)


def _remove(fd, path, mount, inventory):
    # Only remove inspected names. Never discover work during deletion.
    for child_path, expected in inventory.get(path, ()):
        name = child_path.name
        _attached(fd, path)
        if _identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) != expected:
            raise ValueError("runtime entry changed")
        if stat.S_ISDIR(expected[2]):
            with _directory(name, fd) as child:
                if _mount(child) != mount or _identity(os.fstat(child)) != expected:
                    raise ValueError("runtime directory changed")
                _remove(child, child_path, mount, inventory)
                _attached(child, child_path)
                _attached(fd, path)
                os.rmdir(name, dir_fd=fd)
        else:
            _attached(fd, path)
            os.unlink(name, dir_fd=fd)


def _clear(home, panes, isolated=None):
    from .submission_trace_retention import pane_snapshot

    if pane_snapshot(panes)("st-" + home.name) is not False:
        return False
    observed = retention.readers()
    return (home.name not in observed.agents
            and not retention.referenced(home, observed)
            and retention.held(isolated or home, observed) is False)


@contextmanager
def _isolate(parent, home, info):
    # Detach the public launch path before inventory. Existing descriptors
    # follow the rename in /proc, while environment references keep the old path.
    # Never overwrite a newly acquired name on rollback. Require kernel
    # support before moving the home, even on filesystems without renameat2.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise ValueError("exclusive rename unavailable")

    def move(source, destination):
        name = os.fsencode(home.name)
        if rename(source, name, destination, name, 1):  # RENAME_NOREPLACE
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number))

    private = ".retiring-" + secrets.token_hex(16)
    os.mkdir(private, mode=0o700, dir_fd=parent)
    try:
        with _directory(private, parent) as staging:
            move(parent, staging)
            try:
                yield staging, home.parent / private / home.name
            finally:
                if home.name in os.listdir(staging):
                    moved = os.stat(home.name, dir_fd=staging, follow_symlinks=False)
                    if os.path.samestat(info, moved):
                        move(staging, parent)
    finally:
        os.rmdir(private, dir_fd=parent)


def _eligible(rec, cutoff):
    result = rec.get("result") or {}
    ended, torn = rec.get("ended_at"), rec.get("torn_down_at")
    return (rec.get("state") == eph.DONE and rec.get("harness") == "codex"
            and "terminal_release" not in rec and "uid_binding" not in rec
            and rec.get("runtime_report_saved") is True
            and isinstance(result, dict) and result.get("cause") == "report"
            and isinstance(result.get("summary"), str) and result["summary"].strip()
            and result.get("verdict") in eph.job_verdicts(rec)
            and ("report_evidence" not in rec or
                 (rec.get("report_evidence") or {}).get("state") == "posted")
            and all(type(t) in (int, float) and math.isfinite(t) for t in (ended, torn))
            and result.get("at") == ended and 0 < ended <= torn <= cutoff)


def _retire(root, home, cutoff, deadline, panes):
    name = home.name
    with eph.lock(root):
        path = eph.record_path(root, name)
        rec = eph._read_record(root, path, trusted=True)
        eph._validate_ended(path, rec)
        if not _eligible(rec, cutoff):
            return False
        try:
            (Path(root) / "crew" / f"{name}.json").lstat()
            return False
        except FileNotFoundError:
            pass
        with _parent(home) as parent:
            if not _clear(home, panes) or time.monotonic() >= deadline:
                return False
            with _directory(name, parent) as fd:
                info = os.fstat(fd)
                saved, dev, ino, token = rec["runtime_home"]
                if (saved, dev, ino) != (str(home), info.st_dev, info.st_ino) or not (
                        isinstance(token, str) and len(token) == 32 and set(token) <= set("0123456789abcdef")):
                    return False
                marker = ".launch-" + token
                with _directory(marker, fd) as launch:
                    launch_id = _identity(os.fstat(launch))
                # A real sessions directory may be the only copy of the rollouts.
                target = Path(os.readlink("sessions", dir_fd=fd))
                if (not target.is_absolute() or not target.is_dir()
                        or target.resolve(strict=True).is_relative_to(home.parent)):
                    return False
            mount = _mount(parent)
            with _isolate(parent, home, info) as (staging, isolated):
                with _directory(name, staging) as fd:
                    before = _identity(os.fstat(fd))
                    if not os.path.samestat(info, os.fstat(fd)):
                        return False
                    inventory = {}
                    _walk(fd, isolated, mount, deadline, inventory)
                    if (inventory.get(isolated / marker) != launch_id
                            or Path(os.readlink("sessions", dir_fd=fd)) != target):
                        return False
                # Close our own home descriptor before inspecting open files.
                if not _clear(home, panes, isolated) or os.path.lexists(home):
                    return False
                with _directory(name, staging) as fd:
                    current = {}
                    _walk(fd, isolated, mount, deadline, current)
                    if current != inventory or before != _identity(os.fstat(fd)):
                        return False
                    children = {}
                    for child, identity in inventory.items():
                        children.setdefault(child.parent, []).append((child, identity))
                    _remove(fd, isolated, mount, children)
                    _attached(fd, isolated)
                    os.rmdir(name, dir_fd=staging)
                    return True


def sweep(root, minutes, panes):
    if sys.platform != "linux" or not minutes or not os.environ.get("XDG_RUNTIME_DIR"):
        return 0
    cutoff = time.time() - minutes * 60
    deadline = time.monotonic() + BUDGET_S
    homes = []
    for rec in eph.records(root, only=lambda r: r.get("runtime_report_saved") is True):
        name = rec.get("name")
        if time.monotonic() >= deadline:
            break
        if (isinstance(name, str) and eph.is_ephemeral_name(name) and rec.get("state") == eph.DONE
                and type(rec.get("torn_down_at")) in (float, int) and rec["torn_down_at"] <= cutoff):
            home = runtime_home(name)
            if os.path.lexists(home):
                homes.append(home)
    if not homes:
        return 0
    count = 0
    # Rotate retained candidates so one broken batch cannot starve later jobs.
    for home in random.sample(homes, min(BATCH, len(homes))):
        if time.monotonic() >= deadline:
            break
        try:
            count += _retire(root, home, cutoff, deadline, panes)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, eph.Refused, retention.Refused):
            continue
    return count
