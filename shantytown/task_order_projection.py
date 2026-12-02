"""Trusted hook publications for sandbox readers; informational, never a gate.

# arming: library; stats capture publishes only after its transaction commits.
A cut digest identifies recorded rows. It does not attest to later hook delivery.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import time

MAX_BYTES = 65536
MAX_ROWS = 1024
MAX_AGE = 5
REVISION = 1


def unknown(reason):
    return {'status': 'UNKNOWN', 'reason': reason, 'contexts': [],
            'freshness': 'UNKNOWN', 'use_for_gates': False}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _digest(value):
    return hashlib.sha256(_json(value)).hexdigest()


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def _regular(path, limit=MAX_BYTES):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('not a bounded regular file')
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('oversize publication')
        value = json.loads(raw, object_pairs_hook=_object)
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value


def _directory(root):
    root = Path(root).absolute()
    # No redirected parent or publication directory, including upstream links.
    if root.resolve() != root:
        raise ValueError('redirected root')
    directory = root / 'task-order-projections'
    if directory.is_symlink():
        raise ValueError('redirected publication directory')
    return directory


def _binding(root, agent):
    from .ephemeral import is_ephemeral_name
    if not is_ephemeral_name(agent):
        raise ValueError('not a job')
    rec = _regular(Path(root) / 'ephemeral' / (agent + '.json'))
    lifecycle = _regular(Path(root) / 'owned-work' / 'state.json', 1048576).get(agent, {})
    from .task_order import valid_task
    if not isinstance(lifecycle, dict):
        raise ValueError('invalid lifecycle')
    if (rec.get('name') != agent or not valid_task(rec.get('item'))
            or rec.get('state') == 'done' or lifecycle.get('state') != 'live' or not lifecycle.get('launched_at')
            or not lifecycle.get('generation')):
        raise ValueError('unbound job')
    return {'agent': agent, 'task': rec['item'],
            'generation': lifecycle['generation'], 'launched_at': lifecycle['launched_at']}


@contextmanager
def _writer(root, agent):
    from .ephemeral import is_ephemeral_name
    if not is_ephemeral_name(agent):
        raise ValueError("not a job")
    directory = _directory(root)
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory / (agent + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError('not a regular lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield directory / (agent + '.json')


def _write(path, value):
    raw = _json(value)
    if len(raw) > MAX_BYTES:
        raise ValueError('oversize publication')
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix='.projection-')
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _source_snapshot(conn):
    deadline = time.monotonic() + 0.25
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        with conn:
            conn.execute('BEGIN')
            yield
    finally:
        conn.set_progress_handler(None, 0)


def initialize(root, agent):
    """A new sanctioned launch invalidates its predecessor before any read."""
    with _writer(root, agent) as path:
        binding = _binding(root, agent)
        _write(path, dict(binding, schema=REVISION, status='UNKNOWN', reason='session unbound'))


def invalidate(root, agent):
    with _writer(root, agent) as path:
        binding = _binding(root, agent)
        _write(path, dict(binding, schema=REVISION, status='UNKNOWN', reason='publication failed'))


def publish(root, conn, payload, agent, *, now=None, capture_ok=True):
    """Called after commit. Bounds are checked before reusing verdict analysis."""
    from . import task_order
    session = payload.get('session_id')
    if not isinstance(session, str) or not session or len(session) > 256:
        return
    now = time.time() if now is None else now
    with _writer(root, agent) as path:
        binding = _binding(root, agent)
        previous = _regular(path) if path.exists() else {}
        conn.row_factory = None
        with _source_snapshot(conn):  # Never copy a live DB/WAL file.
            contexts = conn.execute('SELECT * FROM task_contexts WHERE agent=? AND session=? '
                'AND ts>=? ORDER BY id DESC LIMIT 1',
                (agent, session, binding['launched_at'])).fetchall()
            if not contexts:
                return  # A delayed pre-launch session cannot overwrite a newer cut.
            if previous.get('generation') == binding['generation']:
                if previous.get('reason') == 'conflicting sessions' or previous.get('session') not in (None, session):
                    _write(path, dict(binding, schema=REVISION, status='UNKNOWN', reason='conflicting sessions', session=previous.get('session')))
                    return
            if contexts[0][4] != binding['task'] or not capture_ok:
                _write(path, dict(binding, schema=REVISION, status='UNKNOWN', reason='capture unbound or failed', session=session))
                return
            columns = [r[1] for r in conn.execute('PRAGMA table_info(task_contexts)')]
            ctx = dict(zip(columns, contexts[0]))
            events = conn.execute('SELECT * FROM task_order_events WHERE context_id=? '
                'AND agent=? AND session=? ORDER BY id LIMIT ?',
                (ctx['id'], agent, session, MAX_ROWS + 1)).fetchall()
            if len(events) > MAX_ROWS:
                _write(path, dict(binding, schema=REVISION, status='UNKNOWN', reason='source bound exceeded'))
                return
        cut = {'context_id': ctx['id'], 'event_id': max((r[0] for r in events), default=0),
               'source_digest': _digest([list(contexts[0]), [list(r) for r in events]])}
        if previous.get('generation') == binding['generation']:
            if previous.get('cut', {}).get('event_id', -1) >= cut['event_id']:
                return  # Duplicate/delayed hooks cannot renew age or regress cuts.
        with sqlite3.connect(':memory:') as scoped:
            scoped.executescript(task_order._SCHEMA)
            scoped.execute('INSERT INTO task_contexts VALUES (?,?,?,?,?,?)', tuple(contexts[0]))
            scoped.executemany('INSERT INTO task_order_events VALUES (?,?,?,?,?,?,?,?,?)', events)
            report = task_order.report_connection(scoped, 0, agent,
                {'scope': 'recorded current-session job task only', 'contexts': [], 'status': 'UNKNOWN'})
        envelope = dict(binding, schema=REVISION, session=session, captured_at=now,
            cut=cut, report=report, status='OBSERVED', use_for_gates=False)
        envelope['payload_digest'] = _digest(envelope)
        if _binding(root, agent) != binding:
            return  # A relaunch during this cut cannot publish into its successor.
        _write(path, envelope)


def read(root, agent, session, *, now=None, expected_cut=None):
    """No SQLite access, refresh request, or authority derived from job env."""
    try:
        directory = _directory(root)
        binding = _binding(root, agent)
        value = _regular(directory / (agent + '.json'))
        if value.get('schema') != REVISION or any(value.get(k) != v for k, v in binding.items()):
            return unknown('projection generation or task mismatch')
        if not session or value.get('session') != session:
            return unknown('projection session unbound or mismatched')
        if value.get('status') != 'OBSERVED':
            return unknown('projection capture unknown')
        digest = value.pop('payload_digest', None)
        if digest != _digest(value):
            return unknown('projection digest mismatch')
        # A digest identifies bytes; it does not validate the report schema.
        report = value.get('report')
        if (not isinstance(report, dict)
                or report.get('status') not in ('OBSERVED', 'UNKNOWN')
                or not isinstance(report.get('contexts'), list)
                or any(not isinstance(context, dict) for context in report['contexts'])):
            return unknown('projection report malformed')
        captured = value['captured_at']
        age = (time.time() if now is None else now) - captured
        if not math.isfinite(age) or age < -1 or age > MAX_AGE:
            return unknown('projection stale or future dated')
        if expected_cut is not None and value['cut'] != expected_cut:
            return unknown('projection cut mismatch')
        # An environment session is a selector, never authentication. Without an
        # independent expected cut, expose observations, not current completeness.
        return dict(value['report'], projection={'age_seconds': age, 'cut': value['cut'],
            'generation': binding['generation'], 'session': session},
            freshness='OBSERVED' if expected_cut is not None else 'UNKNOWN',
            status=value['report']['status'] if expected_cut is not None else 'UNKNOWN',
            reason='recorded as of cut; latest hook coverage not independently confirmed',
            use_for_gates=False)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return unknown('projection missing, unreadable or malformed')


def for_job(root, agent):
    """Select the job-local reader without falling back to a sandbox WAL read."""
    from .ephemeral import is_ephemeral_name
    own = os.environ.get('SHANTY_AGENT', '')
    if not is_ephemeral_name(own):
        return None
    if agent not in (None, own):
        return unknown('foreign job projection refused')
    session = (os.environ.get('CODEX_THREAD_ID') or os.environ.get('CODEX_SESSION_ID')
               or os.environ.get('CLAUDE_CODE_SESSION_ID'))
    return read(root, own, session)


def retire(root, agent):
    """After ledger termination, remove the one retained generation publication."""
    with _writer(root, agent) as path:
        path.unlink(missing_ok=True)
    # Job names are never reused. Late hooks reject the terminal ledger before
    # publication; no unlocked successor shares this path.
    (_directory(root) / (agent + '.lock')).unlink(missing_ok=True)
