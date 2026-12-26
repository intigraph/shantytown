"""Optional second disk for Codex tool shells. Runtime sockets keep their short path."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys

from . import ephemeral as eph


def _private(info):
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700 or not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected a user-owned 0700 directory")


@contextmanager
def _parent(path):
    if not eph._SSH_CONFIG_PATH.fullmatch(str(path)) or path.resolve(strict=True) != path:
        raise ValueError("expected an absolute, sandbox-safe path without symlinks")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _private(os.fstat(fd))
        yield fd
    finally:
        os.close(fd)


def _identity(fd, name):
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    _private(info)
    return [info.st_dev, info.st_ino]


def reserve(root, rec, policy):
    """Caller holds the admission lock through the following launch record write."""
    short = eph.job_tmpdir(rec)
    rec["scratch_tmpdir"] = str(short)
    limit = policy.scratch_jobs
    if not policy.scratch_parent or not limit:
        return
    parent = Path(policy.scratch_parent)
    try:
        if limit != "all":
            unreadable = []
            jobs = eph.records(root, only=eph._is_live, unreadable=unreadable)
            if unreadable:
                raise ValueError("unknown scratch occupancy")
            if sum(bool(job.get("scratch_identity")) for job in jobs) >= limit:
                raise ValueError("scratch job limit reached")
        with _parent(parent) as fd:
            space = os.fstatvfs(fd)
            if space.f_bavail * space.f_frsize < max(1, policy.scratch_min_free_gb * 2**30):
                raise ValueError("insufficient free space")
            # A collision may contain another job's files. Never adopt it for cleanup.
            os.mkdir(short.name, 0o700, dir_fd=fd)
            rec["scratch_identity"] = _identity(fd, short.name)
            rec["scratch_tmpdir"] = str(parent / short.name)
    except (OSError, ValueError, RuntimeError) as error:
        rec["scratch_fallback"] = str(error)
        print(f"{rec['name']}: using {short} for TMPDIR: {error}", file=sys.stderr)


def remove(rec):
    """Use the recorded placement even after configuration changes."""
    path = Path(rec["scratch_tmpdir"])
    try:
        with _parent(path.parent) as fd:
            if path.name != eph.job_tmpdir(rec).name or _identity(fd, path.name) != rec["scratch_identity"]:
                raise ValueError("scratch directory replaced")
            shutil.rmtree(path.name, dir_fd=fd)
        return "removed"
    except FileNotFoundError:
        return "none"
    except (OSError, ValueError, RuntimeError):
        return "kept (TMPDIR identity uncertain)"


def sandbox_arg(arg, args, short_parent):
    """An alternate TMPDIR must match the runtime job and its own writable root."""
    match = re.fullmatch(r'shell_environment_policy\.set\.TMPDIR="(/[A-Za-z0-9_./-]+/stj-[0-9a-f]{16})"', arg)
    if not match:
        return False
    path = Path(match[1])
    short = short_parent / path.name
    if str(path) != match[1] or ".." in path.parts or f'shell_environment_policy.set.XDG_RUNTIME_DIR="{short}/run"' not in args:
        return False
    prefix = "sandbox_workspace_write.writable_roots="
    for value in args:
        if isinstance(value, str) and value.startswith(prefix):
            try:
                roots = json.loads(value[len(prefix):])
            except ValueError:
                return False
            return isinstance(roots, list) and str(path) in roots and str(short) in roots
    return False
