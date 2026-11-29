"""Minimal immutable own-job store; no controller files or credentials copied."""
import json
import os
from pathlib import Path
import stat

from .actor_identity import IdentityError
from . import job_launch

BASE = Path('/var/lib/shantytown/job-stores')


def _plate_data(spec, data):
    """Only the manifest's own item and bounded observation metadata cross UIDs."""
    if (not isinstance(data, dict)
            or set(data) != {'item', 'at', 'session', 'source', 'revision', 'tx'}
            or data['item'] != spec['request']['item'] or data['source'] != 'spawn'
            or type(data['at']) is not int or data['at'] < 0
            or any(data[key] is not None and (type(data[key]) is not int or data[key] < 0)
                   for key in ('revision', 'tx'))
            or data['revision'] == 0
            or data['session'] is not None and (
                not isinstance(data['session'], str) or not 1 <= len(data['session']) <= 256)):
        raise IdentityError('job plate differs from its fixed spawn binding')
    return data


def _read_plate(spec, path, owner, *, private_root=False):
    if private_root:
        root = Path(spec['controller_root']).lstat()
        if not stat.S_ISDIR(root.st_mode) or root.st_uid != owner or root.st_mode & 0o077:
            raise IdentityError('controller plate root must remain private')
    for parent in (path.parent.parent, path.parent):
        meta = parent.lstat()
        if (not stat.S_ISDIR(meta.st_mode) or meta.st_uid != owner
                or not private_root and meta.st_mode & 0o022):
            raise IdentityError('job plate parent custody differs')
    # Check the FD before reading; a controller-owned FIFO must not block the
    # admitted launcher while it holds the UID reservation lock.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != owner
                or meta.st_mode & 0o022 or meta.st_size > 4096):
            raise IdentityError('job plate custody differs')
        try:
            return _plate_data(spec, json.loads(stream.read(4097)))
        except (ValueError, RecursionError) as error:
            raise IdentityError('invalid bounded job plate JSON') from error


def publish_spawn_plate(spec):
    """Project bookkeeping through the existing admitted launch, before UID drop.

    No new privileged operation, caller-selected destination or permission on
    existing metadata is introduced. A missing/invalid observation abstains;
    it never changes launch admission or copies the controller's environment.
    """
    from . import plate_publish
    try:
        verify(spec)
        source = plate_publish.plate_path(spec['controller_root'], spec['principal'])
        data = _read_plate(spec, source, spec['controller_uid'], private_root=True)
        target = plate_publish.plate_path(spec['root'], spec['principal'])
        for parent in (Path(spec['root']), target.parent.parent):
            if parent.stat().st_mode & 0o005 != 0o005:
                return False  # Never repair existing metadata permissions at launch.
        try:
            target.parent.mkdir(mode=0o755)
        except FileExistsError:
            pass
        else:
            # Only the new observation directory: a private launcher umask
            # must not make it impossible for the separate job UID to read.
            os.chown(target.parent, job_launch.OWNER, spec['gid'])
            target.parent.chmod(0o750)
        job_launch.protected(target.parent, directory=True)
        directory = target.parent.stat()
        if (directory.st_gid != spec['gid'] or directory.st_mode & 0o050 != 0o050
                or directory.st_mode & 0o007):
            return False
        if not plate_publish.publish_id(
                spec['root'], spec['principal'], data['item'], session=data['session'],
                _now=data['at'], source='spawn', revision=data['revision'], tx=data['tx']):
            return False
        # Keep the observation root-owned and readable only by this job's
        # dedicated group; other job UIDs do not receive its item metadata.
        os.chown(target, job_launch.OWNER, spec['gid'])
        target.chmod(0o640)
        return True
    except (IdentityError, OSError, ValueError, KeyError):
        return False


def contents(spec):
    """Render only explicit public card fields and disabled admission policy."""
    card = {key: spec[key] for key in ('workspace', 'harness')}
    card.update(name=spec['principal'], role='worker', reports_to=None, pane=None,
                dangerous=True)
    return {
        'crew/' + spec['principal'] + '.json':
            (json.dumps(card, sort_keys=True) + '\n').encode(),
        'shantytown.toml': b'[ephemeral]\nmax_agents = 0\nunattended = false\n'
                          b'require_verified_identity = true\nunattended_uid_ready = false\n',
    }


def _verify(spec, root):
    job_launch.protected(root, directory=True)
    expected = contents(spec)
    plate_dir = 'crew/' + spec['principal']
    plate_file = plate_dir + '/plate.json'
    optional = {plate_dir, plate_file}
    actual = set()
    for path in root.rglob('*'):
        actual.add(str(path.relative_to(root)))
        if len(actual) > len(expected) + 1 + len(optional):
            raise IdentityError('job metadata exceeds its fixed inventory')
    if actual not in (set(expected) | {'crew'}, set(expected) | {'crew', plate_dir},
                      set(expected) | {'crew'} | optional):
        raise IdentityError('job metadata contains missing or additional files')
    if plate_dir in actual:
        job_launch.protected(root / plate_dir, directory=True)
    if plate_file in actual:
        _read_plate(spec, root / plate_file, job_launch.OWNER)
    job_launch.protected(root / 'crew', directory=True)
    for relative, wanted in expected.items():
        path = root / relative
        job_launch.protected(path)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != job_launch.OWNER
                    or info.st_mode & 0o022 or source.read(65537) != wanted):
                raise IdentityError('job metadata differs from its protected manifest')


def verify(spec):
    root = BASE / spec['principal']
    if str(root) != spec['root']:
        raise IdentityError('job metadata path differs from its protected manifest')
    _verify(spec, root)


def prepare(principal, digest):
    """Separate root provisioning component, never a launch-time repair.

    Installers call this only from the admitted immutable application. Interrupted
    staging directories are retained for explicit recovery; no adoption/cleanup.
    """
    if os.geteuid() != 0:
        raise IdentityError('metadata provisioning requires separately admitted root execution')
    spec, actual = job_launch.load(principal)
    if digest != actual or not any(row == spec and sha == digest for row, sha in job_launch.inventory()):
        raise IdentityError('metadata manifest is not in the protected slot plan')
    root = BASE / principal
    if str(root) != spec['root']:
        raise IdentityError('metadata store differs from protected manifest')
    job_launch.protected(BASE.parent, directory=True)
    if not BASE.exists():
        BASE.mkdir(mode=0o755)
    job_launch.protected(BASE, directory=True)
    if os.path.lexists(root):
        verify(spec)
        return 'UNCHANGED'
    staging = BASE / ('.' + principal + '.pending')
    staging.mkdir(mode=0o700)  # exclusive; interrupted state is never overwritten
    (staging / 'crew').mkdir(mode=0o755)
    (staging / 'crew').chmod(0o755)
    for relative, raw in contents(spec).items():
        with os.fdopen(os.open(staging / relative,
                              os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644), 'wb') as output:
            os.fchmod(output.fileno(), 0o644)
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
    staging.chmod(0o755)
    _verify(spec, staging)
    for path in (staging / 'crew', staging):
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    os.rename(staging, root)
    descriptor = os.open(BASE, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return 'CREATED'
