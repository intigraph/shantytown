"""Operator-declared credential delivery, independent of service semantics.

Resolvers run before isolation; payloads only cross process environments or
private files. Launch strings and diagnostic messages never contain payloads.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile

LIMIT = 1024 * 1024
NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
RESERVED = {'HOME', 'USER', 'LOGNAME', 'PATH', 'SHANTY_AGENT', 'SHANTY_ROOT',
            'BEADS_ACTOR', 'SEEDS_ACTOR', 'SEEDS_PRIORITY', 'CODEX_HOME'}


class DeliveryError(ValueError):
    pass


def validate(rows):
    if not isinstance(rows, list):
        raise ValueError('credentials must be an array')
    names = set()
    result = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'name', 'source', 'deliver', 'to'}:
            raise ValueError('invalid declaration')
        name, source, delivery, targets = (row[k] for k in ('name', 'source', 'deliver', 'to'))
        if not isinstance(name, str) or not NAME.fullmatch(name) or name in names or name in RESERVED:
            raise ValueError('invalid name')
        if not isinstance(source, str) or ':' not in source or '\0' in source:
            raise ValueError('invalid source')
        kind, reference = source.split(':', 1)
        if kind == 'file':
            valid = Path(reference).is_absolute()
        elif kind == 'env':
            valid = bool(NAME.fullmatch(reference))
        elif kind == 'command':
            valid = bool(shlex.split(reference))
        else:
            valid = False
        if not valid or delivery not in ('env', 'file'):
            raise ValueError('invalid delivery')
        if (not isinstance(targets, list) or not targets
                or any(t not in ('crew', 'jobs') for t in targets)):
            raise ValueError('invalid targets')
        names.add(name)
        result.append(dict(row, to=tuple(targets)))
    return tuple(result)


def resolve(root, target, *, environ=None, run=subprocess.run):
    from .config import load
    return resolve_rows(load(root).credentials, target, environ=environ, run=run)


def resolve_rows(rows, target, *, environ=None, run=subprocess.run):
    """Resolve only the selected declarations from a validated configuration."""
    env = os.environ if environ is None else environ
    payloads = {}
    for row in rows:
        if target not in row['to']:
            continue
        kind, reference = row['source'].split(':', 1)
        try:
            if kind == 'file':
                fd = os.open(reference, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise ValueError('not regular')
                    value = stream.read(LIMIT + 1).decode()
            elif kind == 'env':
                value = env.get(reference, '')
            else:
                response = run(shlex.split(reference), capture_output=True, text=True,
                               timeout=15, check=False)
                if response.returncode:
                    raise ValueError('resolver failed')
                value = response.stdout
            if not value or len(value.encode()) > LIMIT or '\0' in value:
                raise ValueError('invalid payload')
        except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
            raise DeliveryError(f'credential {row["name"]}: source unavailable') from None
        payloads[row['name']] = {'deliver': row['deliver'], 'value': value}
    return payloads


def materialize(payloads, home, *, uid=None):
    """File deliveries live under the recipient's private home, never a repo."""
    if uid is not None and uid != os.geteuid():
        # No root writes through a recipient-controlled home directory.
        response = subprocess.run(
            [sys.executable, '-m', 'shantytown.credentials', '--root', '/',
             '--materialize-home', str(home)],
            user=uid, group=uid, extra_groups=[], input=json.dumps(payloads),
            capture_output=True, text=True, timeout=20, check=False,
            cwd=str(home), env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(home)})
        if response.returncode or len(response.stdout) > 16 * LIMIT:
            raise DeliveryError('recipient credential delivery unavailable')
        return json.loads(response.stdout)
    env = {}
    for name, payload in payloads.items():
        if payload['deliver'] == 'env':
            env[name] = payload['value']
            continue
        directory = Path(home) / '.shantytown-credentials'
        if directory.is_symlink():
            raise DeliveryError('credential directory must not be a symlink')
        directory.mkdir(mode=0o700, exist_ok=True)
        meta = directory.stat()
        owner = os.getuid() if uid is None else uid
        if meta.st_uid not in (os.getuid(), owner) or stat.S_IMODE(meta.st_mode) != 0o700:
            raise DeliveryError('credential directory must be private')
        if uid is not None and os.geteuid() == 0:
            os.chown(directory, uid, -1)
        fd, path = tempfile.mkstemp(prefix=name + '-', dir=directory)
        with os.fdopen(fd, 'w') as stream:
            stream.write(payload['value'])
            os.fchmod(stream.fileno(), 0o600)
            if uid is not None and os.geteuid() == 0:
                os.fchown(stream.fileno(), uid, -1)
        env[name] = path
    return env


def protected_payloads(spec, target="jobs"):
    """Use the controller's authority, never the privileged introducer's."""
    import pwd
    if os.getuid() == spec['controller_uid']:
        return resolve(spec['controller_root'], target)
    controller = pwd.getpwuid(spec['controller_uid'])
    response = subprocess.run(
        [sys.executable, '-m', 'shantytown.credentials', '--root', spec['controller_root'],
         '--resolve-target', target], user=controller.pw_uid, group=controller.pw_gid, extra_groups=[],
        env={'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': controller.pw_dir},
        cwd=controller.pw_dir, capture_output=True, text=True, timeout=40, check=False)
    if response.returncode or len(response.stdout) > 16 * LIMIT:
        raise DeliveryError('credential resolution unavailable')
    return json.loads(response.stdout)


@contextmanager
def delivery_environment(root, target, *, environ=None):
    """Keep controller-side file deliveries private and bounded to one operation."""
    env = dict(os.environ if environ is None else environ)
    payloads = resolve(root, target)
    with tempfile.TemporaryDirectory(prefix='shantytown-credentials-') as home:
        env.update(materialize(payloads, home))
        yield env


def _require_ordinary_job(root, name):
    """The shell wrapper cannot establish a single-use isolated alert home."""
    from . import ephemeral, investigate_alert
    if not ephemeral.is_ephemeral_name(name):
        return
    rec = ephemeral.read(root, name) if root is not None else None
    if not isinstance(rec, dict) or rec.get('name') != name:
        raise DeliveryError('job ledger unavailable')
    if investigate_alert.alert_ticket(rec) or investigate_alert.bound_triage(rec):
        raise DeliveryError('alert triage requires a protected job slot')


def provider_key_available(card, root, key):
    """Check only the requested key, without materializing files or unrelated secrets."""
    from . import actor_identity, isolated_launch
    from .config import load
    from .ephemeral import is_ephemeral_name

    rows = load(root).credentials
    target = 'jobs' if is_ephemeral_name(card.name) else 'crew'
    row = actor_identity._policy(actor_identity.POLICY_PATH, for_principal=card.name)
    matching = [item for item in rows if item['name'] == key and target in item['to']]
    if matching and matching[0]['deliver'] != 'env':
        return False
    payloads = resolve_rows(matching, target)
    environment = {key: payloads[key]['value'] if key in payloads else os.environ.get(key, '')}
    # With no credential declarations standing sessions use the reset wrapper.
    keys = tuple(payloads) if rows or target == 'jobs' else None
    child = isolated_launch.inherited_environment(row, environment, credential_keys=keys)
    return bool(child.get(key, '').strip())


def wrap(card, launch, root):
    _require_ordinary_job(root, card.name)
    from .config import load
    if root is None or not load(root).credentials:
        from .job_forgejo_auth import wrap as old_wrap
        return old_wrap(card, launch, root, isolate=True)
    # A pane starts in the target checkout, which may contain an older copy of
    # this package. Resolve the introducer from the installed runtime instead.
    return shlex.join([sys.executable, '-P', '-m', 'shantytown.credentials', '--root',
                       str(Path(root).resolve()), '--name', card.name, '--command', launch])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--name')
    parser.add_argument('--command')
    parser.add_argument('--resolve-target', choices=['crew', 'jobs'])
    parser.add_argument('--materialize-home')
    args = parser.parse_args(argv)
    try:
        if args.materialize_home:
            payloads = json.loads(sys.stdin.read(16 * LIMIT + 1))
            print(json.dumps(materialize(payloads, args.materialize_home)))
            return 0
        if args.resolve_target:
            print(json.dumps(resolve(args.root, args.resolve_target)))
            return 0
        from . import actor_identity
        from .isolated_launch import execute
        from .protocols import Agent
        _require_ordinary_job(args.root, args.name)
        row = actor_identity._policy(actor_identity.POLICY_PATH, for_principal=args.name)
        from .ephemeral import is_ephemeral_name
        from .config import config_path
        target = 'jobs' if is_ephemeral_name(args.name) else 'crew'
        controller_uid = config_path(Path(args.root)).stat().st_uid
        payloads = protected_payloads({'controller_uid': controller_uid,
                                       'controller_root': args.root}, target)
        home = row['home'] if row else str(Path.home())
        values = materialize(payloads, home, uid=row['uid'] if row else None)
        return execute(Agent(name=args.name), args.command, {**os.environ, **values},
                       credential_keys=tuple(values))
    except (DeliveryError, OSError, ValueError):
        print('credential delivery unavailable; nothing launched', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
