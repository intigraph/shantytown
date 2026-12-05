"""Forge credentials stay in process environments, never launch command strings."""
from __future__ import annotations

from .deployment_values import forge_value

import os
from pathlib import Path
import stat


class CredentialError(ValueError):
    pass


def token(environ=None):
    env = os.environ if environ is None else environ
    if forge_value('AUTH_ERROR', env):
        raise CredentialError('Forgejo PR authentication unavailable: forge_token_ref resolution failed')
    if value := forge_value('TOKEN', env):
        return value
    explicit = forge_value('TOKEN_FILE', env)
    # Crew commands have no job wrapper to project the delivered host reference.
    # Resolve the file here; values stay in process memory and out of launch argv.
    home = Path(env.get('HOME') or Path.home())
    path = Path(explicit).expanduser() if explicit else home / '.forgejo_token'
    reference = 'SHANTY_FORGE_TOKEN_FILE' if explicit else str(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or stat.S_IMODE(meta.st_mode) != 0o600:
                raise ValueError('private regular file required')
            value = stream.read(1024 * 1024 + 1)
            if len(value) > 1024 * 1024:
                raise ValueError('too large')
            value = value.rstrip('\r\n')
            if not value or any(c in value for c in '\r\n\0'):
                raise ValueError('invalid token')
            return value
    except (OSError, ValueError, UnicodeError):
        raise CredentialError(
            f'Forgejo PR authentication unavailable: {reference} must be a readable '
            '0600 regular file containing a nonempty single-line token') from None
