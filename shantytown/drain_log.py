"""Keep what a queue drain prints to stderr in a bounded, owner-only log.

# arming: library; the queue drain in cli.py and a refused drain call it.

A drain runs detached with its stderr on the null device. The launcher's reasons
for a queued launch (a refused trust guard, a prompt st does not recognise) were
printed there and lost, and the failure notice could not say where to look.

Only st's own lines are kept. A child process that inherits the descriptor
still writes to the original stderr: its raw output was never reviewed for what
it discloses. Each line is masked before it is cut or stored.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path

NAME = "queue-drain.log"
OLD = NAME + ".1"
#: Bytes per segment. One old segment is kept, so the log never exceeds twice this.
LIMIT = 1024 * 1024
#: Characters stored per line, and characters held while a line is incomplete.
LINE_MAX = 4096
PENDING_MAX = 64 * 1024
#: A stopped writer must not hold up launches: after this long the line is lost.
LOCK_WAIT_S = 1.0
#: Lines left out after an unfinished key header. Without a bound, one stray
#: header would silence the rest of the drain.
KEY_LINES = 200

_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_URL_USER = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/@]+@")
_active: "_Tee | None" = None


def path(root) -> Path:
    from .ephemeral import ledger_dir
    return ledger_dir(root) / NAME


def _open(name, directory):
    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
                 | os.O_NONBLOCK | os.O_CLOEXEC, 0o600, dir_fd=directory)
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                or meta.st_nlink != 1):
            raise ValueError("unsafe drain log file")
        if meta.st_mode & 0o077:
            os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def append(root, data: bytes, *, limit: int = LIMIT) -> None:
    """Append under a lock that every drain of this root shares, so two of them
    never rotate at once or write into a segment that was just replaced."""
    append_segment(root, data, name=NAME, wait=LOCK_WAIT_S, limit=limit)


def append_segment(root, data, *, name, wait, limit=LIMIT):
    from .ephemeral import _ledger_directory, _lock_file, ledger_dir
    data = data[-limit:]
    if Path(name).name != name or name in ("", ".", ".."):
        raise ValueError("invalid log name")
    old = name + ".1"
    lock_name = ".queue-drain-log.lock" if name == NAME else f".{name}.lock"
    with _lock_file(root, lock_name) as lock:
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise
                time.sleep(0.01)
        with _ledger_directory(root, ledger_dir(root), create=True) as directory:
            fd = _open(name, directory)
            try:
                size = os.fstat(fd).st_size
                if size and size + len(data) > limit:
                    # Never rotate over a file that is not ours to replace.
                    os.close(_open(old, directory))
                    if size > limit:
                        # Written under a larger limit: keep only its tail.
                        tail = os.pread(fd, limit, size - limit)
                        os.ftruncate(fd, 0)
                        _write(fd, tail)
                    os.rename(name, old, src_dir_fd=directory, dst_dir_fd=directory)
                    os.close(fd)
                    fd = -1
                    fd = _open(name, directory)
                _write(fd, data)
            finally:
                if fd >= 0:
                    os.close(fd)


def _write(fd, data):
    while data:
        data = data[os.write(fd, data):]


class _Tee:
    """sys.stderr for one drain: pass every write through, and log whole lines.

    No log failure may reach the launcher, so it is kept in `error` for the
    failure notice to report."""

    def __init__(self, root, stream):
        self.root, self.stream = root, stream
        self.error = ""
        self._pending = ""
        self._key_lines = 0
        self._lock = threading.RLock()

    def __getattr__(self, name):          # fileno, isatty, buffer, encoding ...
        return getattr(self.stream, name)

    def write(self, text):
        written = self.stream.write(text)
        with self._lock:
            *lines, rest = (self._pending + text).split("\n")
            # The start of a line is what gets stored, so the end can go.
            self._pending = rest[:PENDING_MAX]
            for line in lines:
                self.record(self._without_key(line))
        return written

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def finish(self):
        with self._lock:
            rest, self._pending = self._pending, ""
            if rest:
                self.record(self._without_key(rest))

    def record(self, line):
        try:
            text = self._clean(line)
            if text:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                append(self.root, f"{stamp} [{os.getpid()}] {text}\n".encode(errors="replace"))
        except Exception as error:  # noqa: BLE001 — a log never stops a launch
            self.error = type(error).__name__
        else:
            self.error = ""

    def _without_key(self, line):
        """A private key spans lines, and only its first and last say what it is."""
        if self._key_lines:
            if not (end := _KEY_END.search(line)):
                self._key_lines -= 1
                return ""
            self._key_lines, line = 0, line[end.end():]
        while begin := _KEY_BEGIN.search(line):
            end = _KEY_END.search(line, begin.end())
            self._key_lines = 0 if end else KEY_LINES
            line = line[:begin.start()] + "[REDACTED KEY]" + (line[end.end():] if end else "")
        return line

    @staticmethod
    def _clean(line):
        from .jobs import mask_secrets
        line = "".join(c if c.isprintable() else " " for c in line)
        # Mask before the cut: half a token is no longer recognisable.
        return _URL_USER.sub(r"\1[REDACTED]@", mask_secrets(line))[:LINE_MAX].rstrip()


@contextlib.contextmanager
def keep(root):
    """Log this process's stderr lines for the length of one drain."""
    global _active
    before, tee = _active, _Tee(root, sys.stderr)
    _active = tee
    try:
        with contextlib.redirect_stderr(tee):
            yield
    except BaseException as error:
        tee.finish()
        with contextlib.suppress(Exception):
            for line in f"drain ended: {type(error).__name__}: {error}".splitlines():
                tee.record(tee._without_key(line))
        raise
    finally:
        tee.finish()
        _active = before


def refused(root, why: str) -> None:
    """Keep the one line of a drain that was refused before it began.

    A root without a ledger has no queue, and a refusal must not create one."""
    from .ephemeral import ledger_dir
    if ledger_dir(root).is_dir():
        _Tee(root, sys.stderr).record(f"drain refused: {why}")


def failure(subject: str, cause: str) -> str:
    """Log that `subject` failed, and return the words that name the log.

    Empty outside a drain: that launch printed to its own caller. The marker
    line ties the job to the lines above it and proves the log is writable, so
    a notice never names a file that is not there."""
    if _active is None:
        return ""
    _active.finish()
    _active.record(f"{subject}: {cause}")
    if _active.error:
        return f"; launcher log not written ({_active.error})"
    return f"; launcher log: {path(_active.root)}"
