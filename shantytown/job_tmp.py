"""Optional second disk for a job's temporary files. Runtime sockets keep their short path.

Codex gets it as the TMPDIR of its tool shells, Claude Code for its whole process
(`claude_env`). Removing a Claude job's folder is `job_scratch.end`: it also holds the
session's scratchpad, which can be evidence or unfinished work.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys

from . import discard, ephemeral as eph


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


def _unplaced(rec, short):
    """Name the folder the job uses without placement. A Claude job has none of its
    own: it writes straight to /tmp, and a path here would claim otherwise."""
    if rec.get("harness") == "claude":
        rec.pop("scratch_tmpdir", None)
    else:
        rec["scratch_tmpdir"] = str(short)


def enabled(policy) -> bool:
    return bool(policy.scratch_parent and policy.scratch_jobs)


def reserve(root, rec, policy):
    """Choose and persist placement under the caller's admission lock."""
    if not enabled(policy):
        eph.write(root, rec)
        return
    short = eph.job_tmpdir(rec)
    _unplaced(rec, short)
    rollback = None
    with ExitStack() as stack:
        try:
            rollback = _place(root, rec, policy, short, stack)
        except (OSError, ValueError, RuntimeError) as error:
            stack.close()
            rec["scratch_fallback"] = str(error)
            usual = short if "scratch_tmpdir" in rec else eph.JOB_TMP_PARENT
            print(f"{rec['name']}: using {usual} for TMPDIR: {error}", file=sys.stderr)
        try:
            eph.write(root, rec)
        except BaseException:
            # Directory sync can fail after the atomic rename. Clear only
            # this exact reservation while admission is still locked.
            if rollback is not None:
                published = eph.read(root, rec["name"]) == rec
                rec.pop("scratch_identity")
                _unplaced(rec, short)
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
    made = False
    identity = None

    def undo():
        # Never adopt a collision. Before the first successful stat, rmdir
        # alone can unwind an empty leaf without traversing it.
        if not made:
            return
        try:
            if identity is not None:
                current = os.stat(short.name, dir_fd=fd, follow_symlinks=False)
                if [current.st_dev, current.st_ino] != identity:
                    raise ValueError("scratch directory replaced")
            os.rmdir(short.name, dir_fd=fd)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            print(f"scratch rollback kept {parent / short.name}: {error}", file=sys.stderr)

    handles = stack.enter_context(ExitStack())
    rollback = stack.enter_context(ExitStack())
    rollback.callback(undo)
    os.mkdir(short.name, 0o700, dir_fd=fd)
    made = True
    identity = _identity(fd, short.name)
    leaf = os.open(short.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    handles.callback(os.close, leaf)
    created = os.fstat(leaf)
    if [created.st_dev, created.st_ino] != identity:
        raise ValueError("scratch directory replaced")
    rec["scratch_identity"] = identity
    rec["scratch_tmpdir"] = str(parent / short.name)
    return rollback


_MOUNTINFO = Path("/proc/self/mountinfo")


def _has_mount(path):
    # Bind mounts can share the leaf's device. Inspect the whole subtree
    # before changing even a sibling of the mount point.
    lines = _MOUNTINFO.read_bytes().splitlines()
    if not lines:
        raise ValueError("empty mountinfo")
    for line in lines:
        left, sep, _ = line.partition(b" - ")
        fields = left.split(b" ")
        if not sep or len(fields) < 6 or not fields[4].startswith(b"/"):
            raise ValueError("invalid mountinfo")
        mount = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
        if Path(os.fsdecode(mount)).is_relative_to(path):
            return True
    return False


def remove(rec, root=None):
    """Use the recorded placement even after configuration changes.

    With a state root the folder is discarded (discard.py): gone from its place
    at once, its files deleted when the caller has the time."""
    path = Path(rec["scratch_tmpdir"])
    try:
        with _parent(path.parent) as fd:
            if path.name != eph.job_tmpdir(rec).name:
                raise ValueError("unexpected scratch name")
            if _has_mount(path):
                return "kept (mount inside)"
            try:
                leaf = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                return "none"
            try:
                info = os.fstat(leaf)
                _private(info)
                if [info.st_dev, info.st_ino] != rec["scratch_identity"]:
                    raise ValueError("scratch directory replaced")
                if root is None:
                    discard.empty(leaf, info.st_dev)
                else:
                    discard.aside(root, path, owner=rec["name"], identity=rec["scratch_identity"])
                    return "removed"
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


def unplaceable(rec) -> str:
    """Why a Claude job of this kind stays in /tmp whatever the limits say, or ""."""
    if rec.get("uid_binding"):
        # Every unattended job is one. Only a privileged step could give another user a
        # private folder here, and the operator stages that job's environment beforehand.
        return "the job runs under its own UID"
    if rec.get("job") == "apply":
        return "an apply can outlive its pane"
    return ""


def claude_folder(rec) -> Path | None:
    """The folder reserved for a Claude job, from its record; None for any other job."""
    if (rec or {}).get("harness") != "claude" or not rec.get("scratch_identity"):
        return None
    return Path(rec["scratch_tmpdir"])


#: TMPDIR reaches everything the job starts. CLAUDE_CODE_TMPDIR is where Claude Code puts
#: `claude-<uid>/`, with its scratchpad and task output. Measured with 2.1.358: without it
#: that folder follows TMPDIR, and with both it wins. Name both, so that neither an
#: inherited value nor a change of that order splits one job over two disks.
CLAUDE_KEYS = ("TMPDIR", "CLAUDE_CODE_TMPDIR")


def claude_env(rec) -> dict:
    """Launch environment of a placed Claude job; {} leaves the launch as it always was."""
    path = claude_folder(rec)
    if path is None:
        return {}
    try:
        with _parent(path.parent) as fd:
            if path.name != eph.job_tmpdir(rec).name or _identity(fd, path.name) != rec["scratch_identity"]:
                raise ValueError("scratch directory replaced")
    except (OSError, ValueError, RuntimeError) as error:
        raise eph.Refused(f"job scratch folder {path} is not the reserved one ({error}); "
                          "refusing to launch") from None
    return dict.fromkeys(CLAUDE_KEYS, str(path))


def without_claude_env(env, rec) -> dict:
    """`env` for a process that outlives the job whose shell starts it.

    The teardown and the drain it runs are started from inside the job. With the job's
    TMPDIR they would hand a removed folder to `mktemp` and to the next job's launch."""
    path = claude_folder(rec)
    return {key: value for key, value in env.items()
            if path is None or key not in CLAUDE_KEYS or value != str(path)}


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
