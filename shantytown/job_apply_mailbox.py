"""Linux apply mailbox. Both ends authenticate the kernel peer before sending data."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import struct

from . import ephemeral as eph, job_mailbox
from .actor_identity import IdentityError


def _peer(sock, uid):
    credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII'))
    if struct.unpack('iII', credentials)[1] != uid:
        raise IdentityError('wrong apply mailbox peer')


def _address(digest):
    return '\0st-apply-' + digest


def submit(spec, digest, message):
    raw = json.dumps(message).encode()
    if len(raw) > 16384:
        raise IdentityError('job message exceeds input bound')
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(10)
        client.connect(_address(digest))
        _peer(client, spec['controller_uid'])
        client.sendall(raw)
        expected = ('CONSUMED ' if message == {'kind': 'consume-apply'} else 'QUEUED ') + digest
        if client.recv(128) != expected.encode():
            raise IdentityError('apply request unavailable or already consumed')


def _record(spec, digest):
    if os.geteuid() != spec['controller_uid'] or spec['request']['job'] != 'apply':
        raise IdentityError('apply controller required')
    rec = eph.read(spec['controller_root'], spec['principal'])
    if (not rec or rec.get('name') != spec['principal'] or rec.get('job') != 'apply'
            or rec.get('uid_binding') != {'uid': spec['uid'], 'sha256': digest}):
        raise IdentityError('apply request unavailable')
    return rec


def _state(rec, spec, digest):
    state = rec.get('apply_messages', dict(version=1, uid=spec['uid'], sha256=digest,
                                           turns={}, result=None))
    return job_mailbox.validate(state, spec, digest)


def poll(spec, digest):
    return _state(_record(spec, digest), spec, digest)


def receive(spec, digest, message):
    root = Path(spec['controller_root'])
    with eph.lock(root):
        rec = _record(spec, digest)
        if rec.get('state') != eph.LIVE:
            raise IdentityError('apply request unavailable')
        if message == {'kind': 'consume-apply'}:
            if 'apply_consumed' in rec:
                raise IdentityError('apply request already consumed')
            rec['apply_consumed'] = digest
            reply = 'CONSUMED '
        else:
            state = _state(rec, spec, digest)
            job_mailbox.update(state, job_mailbox.payload(message))
            rec['apply_messages'] = state
            reply = 'QUEUED '
        eph.write(root, rec, _apply_update=True)
    return (reply + digest).encode()


def serve(spec, digest, parent, ready):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(_address(digest))
        listener.listen(4)
        listener.settimeout(1)
        os.write(ready, b'1')
        os.close(ready)
        while os.getppid() == parent:
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            with conn:
                try:
                    conn.settimeout(5)
                    _peer(conn, spec['uid'])
                    raw = conn.recv(16385)
                    if len(raw) <= 16384:
                        conn.sendall(receive(spec, digest, json.loads(raw)))
                except (IdentityError, OSError, ValueError, RecursionError, eph.Refused):
                    # Closing without the exact receipt refuses even an uncertain write.
                    continue


def start(spec, digest):
    """Split before loading job credentials. Never pass the launch lock to the listener."""
    import pwd
    import resource
    from .job_launch import drop_identity

    parent = os.getpid()
    read_fd, ready = os.pipe()
    if not os.fork():
        try:
            os.closerange(0, ready)
            os.closerange(ready + 1, resource.getrlimit(resource.RLIMIT_NOFILE)[0])
            uid = spec['controller_uid']
            drop_identity(dict(uid=uid, gid=pwd.getpwuid(uid).pw_gid))
            serve(spec, digest, parent, ready)
        finally:
            os._exit(0)
    os.close(ready)
    with os.fdopen(read_fd, 'rb') as pipe:
        if pipe.read(1) != b'1':
            raise IdentityError('apply controller mailbox unavailable')
