"""Forge credentials stay in process environments, never launch command strings."""
from __future__ import annotations

import os
from pathlib import Path
import stat


class CredentialError(ValueError):
    pass


def token(environ=None):
    env = os.environ if environ is None else environ
    if env.get('SHANTY_FORGEJO_AUTH_ERROR'):
        raise CredentialError('Forgejo PR authentication unavailable: forgejo_token_ref resolution failed')
    if value := env.get('SHANTY_FORGEJO_TOKEN'):
        return value
    if path := env.get('SHANTY_FORGEJO_TOKEN_FILE'):
        try:
            fd = os.open(Path(path).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd) as stream:
                meta = os.fstat(stream.fileno())
                if not stat.S_ISREG(meta.st_mode) or stat.S_IMODE(meta.st_mode) != 0o600:
                    raise ValueError('private regular file required')
                value = stream.read(1024 * 1024 + 1)
                if len(value) > 1024 * 1024:
                    raise ValueError('too large')
                return value.rstrip('\r\n')
        except (OSError, ValueError, UnicodeError):
            raise CredentialError('SHANTY_FORGEJO_TOKEN_FILE must be a readable 0600 regular file') from None
    return ''
