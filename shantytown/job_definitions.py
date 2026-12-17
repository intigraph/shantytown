"""Quipu-owned job lifecycles; no embedded transition or file fallback.

Only the registry identities are code. Resolved content and its digest are run
record data. Broker signing/binding of this pin is za4f.19.3 / phase two.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import signal
import shutil
import subprocess
import time

NAMES = {'task': 'st-ephemeral-task-v1', 'review': 'st-ephemeral-review-v1',
         'code-change': 'st-code-change-v1'}
MAX_REPLY = 256 * 1024


class DefinitionUnavailable(ValueError):
    pass


def _bounded_run(args, *, stdout, stderr, timeout):
    """Drain at most one bounded definition; kill our own process group on exit."""
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    total = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    raise subprocess.TimeoutExpired(args, timeout)
                chunk = os.read(process.stdout.fileno(), min(65536, MAX_REPLY + 1 - total))
                if not chunk:
                    selector.unregister(process.stdout)
                    break
                total += len(chunk)
                if total > MAX_REPLY:
                    raise DefinitionUnavailable('Quipu definition reply exceeds bound')
                stdout.write(chunk)
        process.wait(timeout=max(.001, deadline-time.monotonic()))
        return subprocess.CompletedProcess(args, process.returncode)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        process.stdout.close()


def definition_digest(raw: dict) -> str:
    """Use the same canonical JSON at resolution and at Shuttle start."""
    encoded = json.dumps(raw, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=True, allow_nan=False).encode('ascii')
    return hashlib.sha256(encoded).hexdigest()


def resolve(kind, *, expected=None, runner=None):
    if kind not in (*NAMES, 'merge', 'triage', 'apply'):
        raise DefinitionUnavailable(f'unknown job kind {kind!r}')
    name = NAMES['task'] if kind in ('merge', 'triage', 'apply') else NAMES[kind]
    if expected is not None and not re.fullmatch(r'[0-9a-f]{64}', expected):
        raise DefinitionUnavailable('invalid pinned definition digest')
    binary = shutil.which('shuttle')
    if not binary:
        raise DefinitionUnavailable('Shuttle definition resolver unavailable')
    args = [binary, 'definition', name, '--version', '1']
    if expected is not None:
        args += ['--digest', expected]
    # stdout is a definition, never credentials. Spool to a private temp file so
    # a faulty CLI cannot allocate an unbounded captured string in this process.
    import tempfile
    try:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            reply = (runner or _bounded_run)(args, stdout=output, stderr=errors, timeout=10)
            if reply.returncode != 0:
                raise DefinitionUnavailable('Quipu definition resolver refused or unavailable')
            output.seek(0)
            payload = output.read(MAX_REPLY + 1)
        if len(payload) > MAX_REPLY:
            raise DefinitionUnavailable('Quipu definition reply exceeds bound')
        reply = json.loads(payload)
        raw, digest = reply['definition'], reply['digest']
        if (not re.fullmatch('[0-9a-f]{64}', digest) or definition_digest(raw) != digest
                or (expected is not None and expected != digest)):
            raise DefinitionUnavailable('Quipu definition pinned digest mismatch')
        if raw['name'] != name or raw['version'] != '1':
            raise DefinitionUnavailable('Quipu definition identity mismatch')
        if (not isinstance(raw['initial'], str) or not isinstance(raw['terminal'], list)
                or not isinstance(raw['transitions'], list) or not raw['transitions']):
            raise DefinitionUnavailable('Quipu definition state machine malformed')
        # A valid digest authenticates content, not its shape. Refuse before a
        # signer starts a run that next_state cannot safely fold.
        if any(not isinstance(t, dict) or any(
                not isinstance(t.get(field), str) or not t[field]
                for field in ('step', 'from', 'to')) for t in raw['transitions']):
            raise DefinitionUnavailable('Quipu definition state machine malformed')
        return raw, digest
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, DefinitionUnavailable):
            raise
        raise DefinitionUnavailable('Quipu definition resolution UNKNOWN') from None
