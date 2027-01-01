"""Carry a forced continuation across agy's separate hook processes."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import sys

from .agy import private_write


def _session(native):
    if not isinstance(native, dict):
        raise ValueError('invalid agy event')
    session = native.get('conversationId')
    if not isinstance(session, str) or not re.fullmatch(r'[a-zA-Z0-9_][-a-zA-Z0-9_.:]{0,255}', session):
        raise ValueError('invalid agy conversation')
    paths = native.get('workspacePaths', [])
    if (not isinstance(paths, list) or any(not isinstance(p, str) or not p.strip() for p in paths)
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


def _generation(path, *, initialize=False):
    # A Stop may arrive before any prompt. Empty markers from older versions
    # still mean claimed, and malformed state must not grant another retry.
    try:
        with path.open('rb') as marker:
            token = marker.read(33)
    except FileNotFoundError:
        # Absence can recur after retirement or a failed rotation. Never let
        # two unrelated turns share a synthetic initial generation.
        if not initialize:
            return None
        fresh = secrets.token_hex(16)
        private_write(path, fresh)
        return fresh.encode()
    return token if re.fullmatch(b'[0-9a-f]{32}', token) else None


def _rotate(settings_path, session):
    path = _marker(settings_path, session)
    with _locked(path):
        try:
            private_write(path, secrets.token_hex(16))
        except OSError:
            # Reject old snapshots even if the replacement failed.
            # The next Stop can initialize a fresh token on recovery.
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # A read-only directory can still have a writable marker.
                with path.open('r+b') as marker:
                    marker.truncate(0)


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
        # A transient directory open or lock failure leaves the old token
        # valid. Retry before handing the prompt to observers.
        for _ in range(2):
            try:
                _rotate(settings_path, session)
                break
            except OSError:
                continue
        else:
            print('st agy hook: Stop turn boundary unrecorded', file=sys.stderr)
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
            generation = _generation(path, initialize=True)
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


def retire(settings_path, conversation_id):
    """Remove one marker after the owner permanently discards a conversation."""
    session = _session({'conversationId': conversation_id})
    path = _marker(settings_path, session)
    with _locked(path):
        path.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=retire.__doc__, allow_abbrev=False)
    parser.add_argument('--settings', required=True)
    parser.add_argument('--retire', required=True, metavar='CONVERSATION_ID')
    args = parser.parse_args()
    try:
        retire(args.settings, args.retire)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
