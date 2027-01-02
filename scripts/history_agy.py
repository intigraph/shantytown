"""Private AGY history storage. No native reader or harness restore path.

Before enabling capture we need a versioned single-conversation export (including
committed journal data, excluding credentials, memory and other conversations),
and a trusted producer binding its final size, hash and revision to the launch's
crew, agent and conversation before scratch teardown. SessionStart's transcriptPath
and conversationId alone prove neither ownership nor completeness. Never take
the expected binding or proof from a job, its environment or a sibling file.

The storage boundary accepts a sealed export in a private staging directory.
Each revision survives independently. A controller retaining the proof can
check status after teardown without reopening the source or feeding history
back to a model. Only synthetic producers exist so far.
"""
import fcntl
import hashlib
import os
import re
import secrets
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Session:
    crew: str
    agent: str
    conversation: str


@dataclass(frozen=True)
class Proof:
    session: Session
    revision: int
    size: int
    sha256: str


def _address(expected, proof):
    if (proof.session != expected
            or not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', part)
                       for part in (expected.crew, expected.agent, expected.conversation))
            or type(proof.revision) is not int or not 0 <= proof.revision < 2**63
            or type(proof.size) is not int or proof.size <= 0
            or not re.fullmatch('[a-f0-9]{64}', proof.sha256)):
        raise ValueError('invalid or foreign AGY export')
    return ('agy', expected.crew, expected.agent, expected.conversation), f'{proof.revision}.snapshot'


def _private(fd, mode):
    info = os.fstat(fd)
    if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode
            or (mode == 0o600 and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
        raise ValueError('unsafe AGY history entry')


@contextmanager
def _directory(root, children=(), *, create=False):
    # Pin every component. A citation symlink allowed for JSONL history must
    # never redirect these opaque snapshots.
    root = Path(root)
    if root.anchor != '/' or '..' in root.parts or root == Path('/'):
        raise ValueError('expected absolute private directory')
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open('/', flags)
    try:
        for i, part in enumerate((*root.parts[1:], *children), 1):
            if create and i >= len(root.parts):
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                os.fsync(fd)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if i >= len(root.parts) - 1:
                _private(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def _verify(directory, name, proof, output=None):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as source:
        _private(fd, 0o600)
        digest = hashlib.sha256()
        remaining = proof.size
        while remaining:
            block = source.read(min(remaining, 1024 * 1024))
            if not block:
                raise ValueError('incomplete AGY snapshot')
            digest.update(block)
            if output is not None and output.write(block) != len(block):
                raise OSError('short AGY write')
            remaining -= len(block)
        if source.read(1) or digest.hexdigest() != proof.sha256:
            raise ValueError('AGY snapshot mismatch')


def status(archive, expected, proof):
    """Report only verified metadata. Missing or damaged evidence is unknown."""
    try:
        parts, name = _address(expected, proof)
        with _directory(archive, parts) as directory:
            _verify(directory, name, proof)
    except (ValueError, OSError, TypeError, AttributeError):
        return {'harness': 'agy', 'status': 'UNKNOWN'}
    return {'harness': 'agy', 'status': 'retained', 'crew': expected.crew,
            'agent': expected.agent, 'conversationId': expected.conversation,
            'revision': proof.revision, 'bytes': proof.size, 'sha256': proof.sha256}


def retain(staging, archive, expected, proof):
    parts, name = _address(expected, proof)
    with _directory(staging) as src, _directory(archive, parts, create=True) as dst:
        temp = '.pending-' + secrets.token_hex(16)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dst)
        try:
            with os.fdopen(fd, 'wb') as output:
                _verify(src, expected.conversation + '.export', proof, output)
                output.flush()
                os.fsync(fd)
            # Serialize resume attempts. A crash between link and unlink would
            # leave two names and make a valid capture fail the private-file check.
            fcntl.flock(dst, fcntl.LOCK_EX)
            try:
                os.stat(name, dir_fd=dst, follow_symlinks=False)
            except FileNotFoundError:
                os.replace(temp, name, src_dir_fd=dst, dst_dir_fd=dst)
                temp = None
            else:
                _verify(dst, name, proof)
        finally:
            if temp is not None:
                os.unlink(temp, dir_fd=dst)
        os.fsync(dst)
    return status(archive, expected, proof)
