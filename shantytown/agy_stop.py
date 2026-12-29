"""Carry a forced continuation across agy's separate hook processes."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat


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
            _marker(settings_path, session).unlink(missing_ok=True)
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
    except OSError:
        # Keep running observers but disallow a continuation we cannot track.
        return None, True
    try:
        path.lstat()
    except FileNotFoundError:
        return path, False
    except OSError:
        return None, True
    return path, True


def response(path, continuing, native, reasons, notes):
    if (continuing or not reasons or not native['fullyIdle']
            or native['terminationReason'] != 'NO_TOOL_CALL'):
        return {}
    reason = '\n'.join(reasons + notes)
    # Two idle callbacks can both finish their hooks before either responds.
    # Only the winner may ask the provider to run again.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        # An existing claim or unavailable storage both rule out a safe retry.
        return {}
    os.close(fd)
    return {'decision': 'continue', 'reason': reason}
