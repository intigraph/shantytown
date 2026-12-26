"""Optional second disk for Codex tool shells. Runtime sockets keep their short path."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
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


def _rollback(fd, name, identity):
    # A failed launch never owns a replacement or a nonempty directory.
    try:
        current = os.lstat(name, dir_fd=fd)
        if [current.st_dev, current.st_ino] != identity:
            raise ValueError("scratch directory replaced")
        os.rmdir(name, dir_fd=fd)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        print(f"scratch rollback kept {name}: {error}", file=sys.stderr)


def reserve(root, rec, policy):
    """Choose and persist placement under the caller's admission lock."""
    short = eph.job_tmpdir(rec)
    rec["scratch_tmpdir"] = str(short)
    rollback = None
    with ExitStack() as stack:
        try:
            if policy.scratch_parent and policy.scratch_jobs:
                rollback = _place(root, rec, policy, short, stack)
        except (OSError, ValueError, RuntimeError) as error:
            stack.close()
            rec["scratch_fallback"] = str(error)
            print(f"{rec['name']}: using {short} for TMPDIR: {error}", file=sys.stderr)
        try:
            eph.write(root, rec)
        except BaseException:
            # Directory sync can fail after the atomic rename. Clear only
            # this exact reservation while admission is still locked.
            if rollback is not None:
                published = eph.read(root, rec["name"]) == rec
                rec.pop("scratch_identity")
                rec["scratch_tmpdir"] = str(short)
                if published:
                    eph.write(root, rec)
            raise
        if rollback is not None:
            # The ledger now owns teardown. Keep the parent pinned until then.
            rollback.pop_all()


def _place(root, rec, policy, short, stack):
    limit = policy.scratch_jobs
    parent = Path(policy.scratch_parent)
    if limit != "all":
        unreadable = []
        jobs = eph.records(root, only=eph._is_live, unreadable=unreadable)
        if unreadable:
            raise ValueError("unknown scratch occupancy")
        if sum(bool(job.get("scratch_identity")) for job in jobs) >= limit:
            raise ValueError("scratch job limit reached")
    fd = stack.enter_context(_parent(parent))
    space = os.fstatvfs(fd)
    if space.f_bavail * space.f_frsize < max(1, policy.scratch_min_free_gb * 2**30):
        raise ValueError("insufficient free space")
    # A collision may contain another job's files. Never adopt it for cleanup.
    os.mkdir(short.name, 0o700, dir_fd=fd)
    # Pin the inode independently of the path check so even a failed
    # validation can unwind without adopting a replacement.
    try:
        leaf = os.open(short.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        stack.callback(os.close, leaf)
        created = os.fstat(leaf)
    except OSError:
        created = os.lstat(short.name, dir_fd=fd)
        _rollback(fd, short.name, [created.st_dev, created.st_ino])
        raise
    identity = [created.st_dev, created.st_ino]
    rollback = stack.enter_context(ExitStack())
    rollback.callback(_rollback, fd, short.name, identity)
    if _identity(fd, short.name) != identity:
        raise ValueError("scratch directory replaced")
    rec["scratch_identity"] = identity
    rec["scratch_tmpdir"] = str(parent / short.name)
    return rollback


def _empty(fd):
    # Module caches contain 0555 directories. Change only an open, owned
    # directory, never a file (possibly hard-linked) or a symlink target.
    info = os.fstat(fd)
    if info.st_uid == os.getuid() and not info.st_mode & stat.S_IWUSR:
        os.fchmod(fd, stat.S_IMODE(info.st_mode) | stat.S_IWUSR)
    for name in os.listdir(fd):
        try:
            if stat.S_ISDIR(os.lstat(name, dir_fd=fd).st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    _empty(child)
                finally:
                    os.close(child)
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            # A concurrent unlink says nothing about the remaining siblings.
            continue


def remove(rec):
    """Use the recorded placement even after configuration changes."""
    path = Path(rec["scratch_tmpdir"])
    try:
        with _parent(path.parent) as fd:
            if path.name != eph.job_tmpdir(rec).name:
                raise ValueError("unexpected scratch name")
            try:
                leaf = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                return "none"
            try:
                info = os.fstat(leaf)
                _private(info)
                if [info.st_dev, info.st_ino] != rec["scratch_identity"]:
                    raise ValueError("scratch directory replaced")
                _empty(leaf)
                if _identity(fd, path.name) != rec["scratch_identity"]:
                    raise ValueError("scratch directory replaced")
                os.rmdir(path.name, dir_fd=fd)
            except FileNotFoundError:
                pass
            finally:
                os.close(leaf)
            try:
                os.lstat(path.name, dir_fd=fd)
            except FileNotFoundError:
                return "removed"
            return "kept (TMPDIR still exists)"
    except (OSError, ValueError, RuntimeError) as error:
        return f"kept (TMPDIR: {error})"


def sandbox_arg(arg, args, rec):
    """An alternate TMPDIR must match the runtime job and its own writable root."""
    match = re.fullmatch(r'shell_environment_policy\.set\.TMPDIR="(/[A-Za-z0-9_./-]+/stj-[0-9a-f]{16})"', arg)
    if not match or not rec or not rec.get("scratch_identity") or match[1] != rec.get("scratch_tmpdir"):
        return False
    path = Path(match[1])
    short = eph.job_tmpdir(rec)
    if not short or short.name != path.name:
        return False
    if str(path) != match[1] or ".." in path.parts or f'shell_environment_policy.set.XDG_RUNTIME_DIR="{short}/run"' not in args:
        return False
    try:
        with _parent(path.parent) as fd:
            if _identity(fd, path.name) != rec["scratch_identity"]:
                return False
    except (OSError, ValueError, RuntimeError):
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
