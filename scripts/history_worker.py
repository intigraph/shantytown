"""Drain stop-worker diagnostics into two bounded private log segments.

# arming: library; st-history-stop-hook.sh's detached worker launcher.
Transcript archives, manifests and custody records are never rotated here.
"""
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys

LIMIT = 2 * 1024 * 1024
CHUNK = 64 * 1024


def private_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError('unsafe worker diagnostic file')
        return fd
    except BaseException:
        os.close(fd)
        raise


def append(raw, data, limit=LIMIT):
    """Serialize segments across agents; never leave a writer on a rotated inode."""
    lock = private_file(raw / '.worker-log.lock')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        while data:
            fd = private_file(raw / 'worker.log')
            try:
                size = os.lseek(fd, 0, os.SEEK_END)
                if size >= limit:
                    # Validate the old segment before replacement as well.
                    old = private_file(raw / 'worker.log.1')
                    os.close(old)
                    # Pre-existing oversized diagnostics keep only their tail.
                    os.lseek(fd, max(0, size - limit), os.SEEK_SET)
                    tail = os.read(fd, limit)
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.ftruncate(fd, 0)
                    with os.fdopen(os.dup(fd), 'wb') as stream:
                        stream.write(tail)
                    os.replace(raw / 'worker.log', raw / 'worker.log.1')
                    continue
                take = min(limit - size, len(data))
                with os.fdopen(os.dup(fd), 'ab') as stream:
                    stream.write(data[:take])
                data = data[take:]
            finally:
                os.close(fd)
    finally:
        os.close(lock)


def run(raw, hook):
    child = subprocess.Popen([hook, '--worker'], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    failed = False
    with child.stdout:
        while chunk := child.stdout.read1(CHUNK):
            try:
                append(raw, chunk)
            except (OSError, ValueError):
                # A log failure must not strand the capture on a full pipe.
                failed = True
    result = child.wait()
    return 1 if failed else result


if __name__ == '__main__':
    # Nobody waits for the archive. At normal priority it took CPU time from the
    # agents on the same host; capture and scrub inherit this value.
    os.nice(10)
    sys.exit(run(Path(sys.argv[1]), sys.argv[2]))
