"""Tend-owned display roster. No decision reader may use these observations."""
from contextlib import redirect_stdout
from copy import copy
import io
import json
import os
from pathlib import Path
import select
import signal
import time

from . import crew_display_cache as cache

CADENCE = 300
FRESH = 300
MAX_AGE = 1800
DEADLINE = 15


def key(a):
    from .crew_display import identity
    from .deployment import local_host
    # identity includes deployment TOML (resolved endpoint/graph/namespace/peers),
    # selected registry/backend and source generation. Session/agent is not scope.
    scope = identity(a, local_host(a.root) or 'local')
    explicit = {name: value for name, value in os.environ.items()
                if name in ('SEEDS_NAMESPACE', 'SEEDS_PREFIX', 'SEEDS_AUDIENCE',
                            'QUIPU_AUDIENCE', 'SHANTY_ONTO_NS', 'SHANTY_TMUX_SOCKET')}
    import hashlib
    return hashlib.sha256(json.dumps([scope, explicit], sort_keys=True).encode()).hexdigest()


def folder():
    path = cache.directory() / 'tend-v1'
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    import stat
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('untrusted tend display directory')
    return path


def observation(a, agents, panes, runtime):
    """Reuse tend's census and the canonical crew work/cycle/peer semantics."""
    from . import cli, triage
    args = copy(a)
    args._tend_display_inputs = (agents, panes, runtime)
    for name in ('display_snapshot', 'count', 'governor', 'pane_state', 'trees',
                 'check_alert_keepers'):
        setattr(args, name, False)
    args.json = True
    # Local canonical rows plus explicit peer coverage. The cadence bounds peer
    # reads too; they are never performed on every heartbeat or by bar readers.
    args.local = False
    args.no_priority_advice = True
    output = io.StringIO()
    with redirect_stdout(output):
        rc = cli._cmd_crew(args)
    if rc:
        raise ValueError('incomplete crew display')
    value = json.loads(output.getvalue())
    if value.get('complete') is not True or value.get('errors'):
        raise ValueError('partial crew display')
    rows = value['agents']
    if any(str(row.get('work', '?')).startswith('?') for row in rows):
        raise ValueError('unknown crew work')
    return dict(rows=rows, busy=sum(row['work'] == triage.BUSY for row in rows),
                total=sum(row['work'] in (triage.BUSY, triage.IDLE) for row in rows),
                coverage=dict(scope=value['scope'], host=value['host'], complete=True))


def bounded_observation(a, agents, panes, runtime):
    """Fork only a bounded read child, inheriting the already-resolved census.

    A private pipe avoids shared stdout/scratch files. The child owns its process
    group so a timeout also reaps any tracker/SSH descendants. No background job
    or persistent producer is started.
    """
    read_fd, write_fd = os.pipe()
    parent = os.getpid()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        try:
            os.setsid()
            # Linux parent-death protection includes descendants, not just the
            # immediate fork, if the supervisor itself exits during this read.
            import sys
            if sys.platform == 'linux':
                import ctypes
                signal.signal(signal.SIGTERM,
                              lambda *_: os.killpg(os.getpgrp(), signal.SIGKILL))
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
                if ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
                    os._exit(2)
                if os.getppid() != parent:
                    os.killpg(os.getpgrp(), signal.SIGKILL)
            body = json.dumps(observation(a, agents, panes, runtime)).encode()
            if len(body) > cache.MAX_BYTES:
                os._exit(2)
            while body:
                body = body[os.write(write_fd, body):]
            os._exit(0)
        except BaseException:
            os._exit(2)
    os.close(write_fd)
    deadline = time.monotonic() + DEADLINE
    body = bytearray()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([read_fd], [], [], remaining)[0]:
                raise ValueError('tend display deadline')
            part = os.read(read_fd, 65536)
            if not part:
                break
            body.extend(part)
            if len(body) > cache.MAX_BYTES:
                raise ValueError('tend display oversized')
        _, status = os.waitpid(pid, 0)
        pid = 0
        if status:
            raise ValueError('tend display read failed')
        return json.loads(body)
    finally:
        os.close(read_fd)
        if pid:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                # The child might not have established its group yet.
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            os.waitpid(pid, 0)


def publish(a, agents, panes, runtime):
    """One producer per scope, including failed attempts; retain complete data."""
    try:
        if getattr(a, 'dry_run', False) or not hasattr(os, 'fork'):
            return
        scope = key(a)
        root = folder()
        with cache._lease(root / (scope + '.lock')):
            attempt = root / (scope + '.attempt')
            now = time.monotonic()
            try:
                prior = cache._load(attempt)
            except (OSError, ValueError):
                prior = {}
            boot = cache.boot_id()
            if (prior.get('boot') == boot and type(prior.get('at')) in (int, float)
                    and 0 <= now - prior['at'] < CADENCE):
                return
            cache._publish(attempt, dict(boot=boot, at=now))
            sampled_at = time.time()
            payload = bounded_observation(a, agents, panes, runtime)
            cache._publish(root / (scope + '.json'), dict(
                version=1, purpose='DISPLAY', decision_eligible=False, complete=True,
                scope=scope, boot=boot, started=now, sampled_at=sampled_at,
                producer_ttl=FRESH, **payload))
    except Exception:
        # Best-effort display cannot change supervision or manufacture free slots.
        return


def read(a):
    scope = key(a)
    value = cache._load(folder() / (scope + '.json'))
    age = time.monotonic() - value['started']
    if (value.get('version') != 1 or value.get('purpose') != 'DISPLAY'
            or value.get('decision_eligible') is not False
            or value.get('complete') is not True or value.get('scope') != scope
            or value.get('boot') != cache.boot_id() or not 0 <= age < MAX_AGE):
        raise ValueError('tend display UNKNOWN')
    return value, age


def status_command(a):
    """Cache-only bar route. Ordinary crew and every decision remain live."""
    if (os.environ.get('QUIPU_AGENT') != 'shanty-status'
            or getattr(a, '_tend_display_inputs', None) is not None
            or any(getattr(a, name, False) for name in
                   ('json', 'governor', 'display_snapshot', 'pane_state', 'trees',
                    'check_alert_keepers', 'local', 'no_priority_advice'))):
        return None
    try:
        value, age = read(a)
        stamp = f"{'STALE ' if age >= FRESH else ''}DISPLAY age={int(age)}s sampled_at={value['sampled_at']}"
        if getattr(a, 'count', False):
            print(f"{value['busy']}/{value['total']} ({stamp})")
        else:
            print(stamp)
            for row in value['rows']:
                print(' '.join(str(row.get(field, '—')) for field in
                               ('host', 'name', 'role', 'state', 'settings', 'work', 'pane')))
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        print('UNKNOWN tend display snapshot')
        return 2
