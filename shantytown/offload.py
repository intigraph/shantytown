"""Foreground protection for an opt-in, single-slot Linux offload peer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import time

from . import isolated_helper, panemem

POLL = 5
MAX_AGE = 15


def busy(path: Path, *, now=None) -> bool:
    """Read one atomic, privacy-limited heartbeat. Unknown means yield."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
                return True
            stamp = info.st_mtime
            data = json.loads(stream.read(1025))
        age = (time.time() if now is None else now) - stamp
        if not 0 <= age < MAX_AGE or not isinstance(data, dict):
            return True
        if any(type(data.get(k)) is not bool for k in ('signed_in', 'gaming', 'heavy_video')):
            return True
        return data['signed_in'] and (data['gaming'] or data['heavy_video'])
    except (OSError, ValueError, RecursionError):
        return True


def control(scope, freeze):
    subprocess.run(['systemctl', '--user', 'freeze' if freeze else 'thaw', scope],
                   check=True, timeout=3)


def watch(path, scope, ready, *, sleep=time.sleep, apply=control):
    # Run outside the job scope so that the watcher can always thaw it.
    frozen = None
    while True:
        wanted = busy(path)
        if wanted != frozen:
            apply(scope, wanted)
            frozen = wanted
        ready()
        sleep(POLL)


def prepare(path, panes, session, *, run=subprocess.run):
    """Prove isolation and start supervision before sending the launch line."""
    if busy(path):
        raise ValueError('foreground busy or signal unknown')
    pane_pid = getattr(panes, 'pane_pid', None)
    pid = int(pane_pid(session) or 0) if pane_pid else 0
    if pid <= 0 or not sys.platform.startswith('linux'):
        raise ValueError('offload needs a Linux pane PID')
    scope, why = panemem.resolve_pane_scope(pid)
    if not scope or not scope.startswith('tmux-spawn-'):
        raise ValueError('offload needs an exclusive tmux pane scope: ' + why)
    # Only the fresh shell is running. Its children inherit its niceness.
    os.setpriority(os.PRIO_PROCESS, pid, max(10, os.getpriority(os.PRIO_PROCESS, pid)))
    if os.getpriority(os.PRIO_PROCESS, pid) < 10:
        raise ValueError('below-normal priority unverified')
    # Exercise the freezer on the empty pane, never on a shared scope.
    control(scope, True)
    control(scope, False)
    run(['systemd-run', '--user', '--collect', '--service-type=notify',
         '--property=BindsTo=' + scope, '--property=After=' + scope,
         '--property=Restart=on-failure', '--property=TimeoutStartSec=10s',
         '--property=WatchdogSec=12s', '--unit=st-offload-' + scope.removesuffix('.scope'),
         *isolated_helper.command('shantytown.offload'), str(path), scope],
        check=True, timeout=15)
    if busy(path):
        raise ValueError('foreground changed during admission')


if __name__ == '__main__':
    address = os.environ['NOTIFY_SOCKET']
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(address)
        watch(Path(sys.argv[1]), sys.argv[2], lambda: sock.send(b'READY=1\nWATCHDOG=1'))
