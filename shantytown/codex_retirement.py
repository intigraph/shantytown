"""Retire only runtime homes created for a specific, reported Codex launch."""
import math
import os
import random
import secrets
import shutil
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


def _walk(fd, mount, remaining, deadline, *, remove=False, depth=0):
    if depth > 32 or _mount(fd) != mount:
        raise ValueError("unexpected runtime tree")
    with os.scandir(fd) as entries:
        for entry in entries:
            remaining -= 1
            # Once the bounded inventory passes, finish this home even if
            # the pass expires. Losing the marker mid-tree prevents retry.
            if remaining < 0 or (not remove and time.monotonic() >= deadline):
                raise ValueError("runtime sweep budget exhausted")
            if depth == 0 and entry.name == "sessions" and not entry.is_symlink():
                raise ValueError("local sessions")
            if entry.is_dir(follow_symlinks=False):
                with _directory(entry.name, fd) as child:
                    remaining = _walk(child, mount, remaining, deadline, remove=remove, depth=depth + 1)
                if remove:
                    os.rmdir(entry.name, dir_fd=fd)
            elif remove:
                os.unlink(entry.name, dir_fd=fd)
    return remaining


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


def _retire(root, home, cutoff, deadline):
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
        with _parent(home) as parent, _directory(name, parent) as fd:
            info = os.fstat(fd)
            saved, dev, ino, token = rec["runtime_home"]
            if (saved, dev, ino) != (str(home), info.st_dev, info.st_ino) or not (
                    isinstance(token, str) and len(token) == 32 and set(token) <= set("0123456789abcdef")):
                return False
            with _directory(".launch-" + token, fd):
                pass
            # A real sessions directory may be the only copy of the rollouts.
            target = Path(os.readlink("sessions", dir_fd=fd))
            if (not target.is_absolute() or not target.is_dir()
                    or target.resolve(strict=True).is_relative_to(home.parent)):
                return False
            mount = _mount(parent)
            _walk(fd, mount, MAX_ENTRIES, deadline)
            if not os.path.samestat(info, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                return False
            _walk(fd, mount, MAX_ENTRIES, deadline, remove=True)
            if not os.path.samestat(info, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                return False
            os.rmdir(name, dir_fd=parent)
            return True


def sweep(root, minutes, panes):
    from .submission_trace_retention import pane_snapshot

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
    pane_alive = pane_snapshot(panes)
    observed = retention.readers()
    count = 0
    # Rotate retained candidates so one broken batch cannot starve later jobs.
    for home in random.sample(homes, min(BATCH, len(homes))):
        if time.monotonic() >= deadline:
            break
        try:
            if (home.name in observed.agents
                    or pane_alive("st-" + home.name) is not False
                    or retention.held(home, observed) is not False):
                continue
            count += _retire(root, home, cutoff, deadline)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, eph.Refused, retention.Refused):
            continue
    return count
