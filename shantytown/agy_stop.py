"""Carry a forced continuation across agy's separate hook processes."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat

from .agy import private_write


def _session(native):
    if not isinstance(native, dict):
        raise ValueError('invalid agy event')
    session = native.get('conversationId')
    if not isinstance(session, str) or not re.fullmatch(r'[a-zA-Z0-9_][-a-zA-Z0-9_.:]{0,255}', session):
        raise ValueError('invalid agy conversation')
    paths = native.get('workspacePaths', [])
    if (not isinstance(paths, list) or any(not isinstance(p, str) or not p for p in paths)
            or not isinstance(native.get('lastUserInput', ''), str)
            or native.get('toolCall') is not None):
        raise ValueError('invalid agy lifecycle payload')

    return session


def _marker(settings_path, session):
    settings = Path(settings_path).resolve()
    directory = settings.parent / '.agy-stop'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError('unsafe agy stop directory')
    key = hashlib.sha256(f'{settings.name}\0{session}'.encode()).hexdigest()
    return directory / key


@contextmanager
def _locked(path):
    # Lock the stable directory because private_write replaces the marker inode.
    # Never hold this lock while running hooks.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError('unsafe agy stop marker')
        yield
    finally:
        os.close(fd)


def _generation(path):
    # A Stop may arrive before any prompt. Empty markers from older versions
    # still mean claimed, and malformed state must not grant another retry.
    try:
        with path.open('rb') as marker:
            token = marker.read(33)
    except FileNotFoundError:
        return b'initial'
    return token if re.fullmatch(b'[0-9a-f]{32}', token) else None


def new_prompt(settings_path, native):
    # A resumed session can replay SessionStart. Only the first invocation
    # with actual user input establishes another opportunity to continue.
    if not isinstance(native, dict):
        return False
    number = native.get('invocationNum')
    if type(number) is not int or number != 0:
        return False
    session = _session(native)
    if native.get('lastUserInput', '').strip():
        try:
            path = _marker(settings_path, session)
            with _locked(path):
                private_write(path, secrets.token_hex(16))
        except OSError:
            # A stale claim can suppress a retry, but must not skip prompt hooks.
            pass
    return True


def state(settings_path, native):
    session = _session(native)
    if (type(native.get('fullyIdle')) is not bool
            or not isinstance(native.get('terminationReason'), str)
            or not native['terminationReason'].strip()):
        raise ValueError('invalid agy stop')
    try:
        path = _marker(settings_path, session)
        with _locked(path):
            generation = _generation(path)
        return (path, generation), generation is None
    except OSError:
        # Keep running observers but disallow a continuation we cannot track.
        return None, True


def response(snapshot, continuing, native, reasons, notes):
    if (continuing or not reasons or not native['fullyIdle']
            or native['terminationReason'] != 'NO_TOOL_CALL'):
        return {}
    reason = '\n'.join(reasons + notes)
    path, generation = snapshot
    # A competing Stop can claim this turn or a prompt can replace it while
    # observers run. Compare and claim in the same critical section.
    try:
        with _locked(path):
            if _generation(path) != generation:
                return {}
            private_write(path, '')
    except OSError:
        return {}
    return {'decision': 'continue', 'reason': reason}
