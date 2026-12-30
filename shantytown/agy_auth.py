"""Token-only HOME for an already admitted isolated AGY launch.

The launcher owns the lifetime of the child and must stop it before leaving
the context. Keep parser probes outside this context and build the replacement
environment separately. Never infer the credential source from inherited HOME.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import math
import os
from pathlib import Path
import stat
import tempfile
import time

from . import agy_headless, config, credentials, crew_credentials, ephemeral, job_launch
from .agy_job import TOKEN_PATH
from .harness import _bound_job

_TOKEN = Path(TOKEN_PATH)


def _admit(root, card, mode):
    name = card.name
    if (mode not in ("pane", "print") or card.harness != "agy"
            or not ephemeral.is_ephemeral_name(name) or card.account
            or card.dangerous or card.harness_options not in (None, {})
            or not card.model or not card.workspace or job_launch.local_job()):
        raise ValueError
    rec = ephemeral._read_record(root, ephemeral._path(root, name), trusted=True)
    if (not _bound_job(rec, name, "agy")
            or not ephemeral.record_is_job(rec, "task", "review")
            or "uid_binding" in rec or rec.get("result") is not None
            or rec.get("model") != card.model or rec.get("account")
            or rec.get("workspace") != str(card.workspace)
            or Path(card.workspace).resolve(strict=True) != Path(card.workspace)
            or not Path(card.workspace).is_dir()
            or not math.isfinite(rec["deadline"]) or rec["deadline"] <= time.time()):
        raise ValueError
    from .agy_isolation import worker_identity
    worker_identity(rec, card)
    credentials._require_ordinary_job(root, name)
    cfg, error = config.load_or_default(root)
    # Never silently substitute the local subscription for a managed delivery.
    if (error or cfg.ephemeral.require_verified_identity
            or any("jobs" in row["to"] for row in cfg.credentials)
            or crew_credentials.selection(root, name) is not None):
        raise ValueError
    if mode == "print":
        agy_headless._binding(root, name)


@contextmanager
def _directory(path):
    # O_NOFOLLOW on the leaf alone would still follow a linked parent.
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_token(source_home):
    with _directory(source_home / _TOKEN.parent) as parent:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(_TOKEN.name, flags, dir_fd=parent), "rb") as src:
            info = os.fstat(src.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or not 0 < info.st_size <= credentials.LIMIT):
                raise ValueError
            data = src.read(credentials.LIMIT + 1)
            if len(data) != info.st_size or not data.strip():
                raise ValueError
    return data, info.st_dev, info.st_ino, info.st_ctime_ns


def staged_token(home):
    try:
        return _read_token(Path(home))
    except (OSError, ValueError):
        raise ValueError("unsafe review summary or changed agy credential") from None


def revalidate(root, card, mode, home, snapshot):
    try:
        _admit(root, card, mode)
        if staged_token(home) != snapshot:
            raise ValueError
    except Exception:
        raise ValueError("isolated agy authentication unavailable") from None


def _stage(source_home, home):
    data, *_ = _read_token(source_home)
    with _directory(home) as base, ExitStack() as stack:
        parent = base
        for part in _TOKEN.parent.parts:
            os.mkdir(part, 0o700, dir_fd=parent)
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                             dir_fd=parent)
            stack.callback(os.close, parent)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(_TOKEN.name, flags, 0o600, dir_fd=parent), "wb") as out:
            out.write(data)


@contextmanager
def isolated_home(root, card, *, mode, source_home):
    """Yield only a fresh HOME path. The trusted launcher supplies both roots."""
    with ExitStack() as stack:
        try:
            root = Path(root)
            if root.resolve(strict=True) != root or os.getuid() != os.geteuid():
                raise ValueError
            _admit(root, card, mode)
            home = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="agy-auth-")))
            _stage(Path(source_home), home)
        except Exception:
            # Policy and OS exceptions can contain private paths or configuration.
            raise ValueError("isolated agy authentication unavailable") from None
        yield home
