"""Manual recovery of space from idle Cargo targets owned by finished jobs."""

from collections import Counter
from contextlib import contextmanager, ExitStack
from functools import lru_cache
import fcntl
import hashlib
from itertools import chain
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time

from . import config, disk, ephemeral as eph, event_cleanup, fleet_storage, item_status, session_budget, work_item


def require(condition, reason):
    if not condition:
        raise eph.Refused(reason)


def _origin(source):
    # The workspace can already have been torn down. The router hashes its
    # original canonical path, even when we read origin from the shared repo.
    identity = subprocess.run(
        ['git', '-C', str(source), 'remote', 'get-url', 'origin'],
        capture_output=True, text=True, check=True, timeout=5,
    ).stdout.strip()
    require(identity, 'missing origin')
    return identity


def _workspace_key(path, identity):
    project = identity.rsplit('/', 1)[-1].removesuffix('.git')
    project = re.sub(r'[^A-Za-z0-9._-]+', '_', project).strip('_') or 'project'
    key = hashlib.sha256(f'{identity}\0{path}'.encode()).hexdigest()[:12]
    return f'{project}-{key}'


def _records(root, skipped):
    for directory, filename in eph.ledger_entries(eph.ledger_dir(root), on_error=lambda reason: skipped.update([reason])):
        if not filename or not filename.startswith(eph.PREFIX) or not filename.endswith('.json'):
            continue
        name = filename[:-5]
        try:
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd) as stream:
                eph._trusted_file(os.fstat(fd))
                row = json.load(stream)
            require(isinstance(row, dict), 'invalid record')
        except (OSError, ValueError, eph.Refused) as exc:
            reason = str(exc) if isinstance(exc, eph.Refused) else type(exc).__name__
            skipped[reason] += 1
            yield name, None
            continue
        yield name, row


def _claims(root, builds, targets, *, report=True):
    """A malformed record can block its own keys without poisoning other jobs."""
    claims = {target: [] for target in targets}
    protected = set()

    def protect(workspace):
        # Even a missing origin must not turn a recorded worktree into output.
        if workspace.is_relative_to(builds):
            parts = workspace.relative_to(builds).parts
            if parts:
                protected.add(parts[0])
            else:
                protected.update(targets)
        elif builds.is_relative_to(workspace):
            protected.update(targets)

    clones = {}
    for target in targets:
        prefix, _, suffix = target.rpartition('-')
        if eph.is_ephemeral_name(prefix) and re.fullmatch('[a-f0-9]{12}', suffix):
            clones.setdefault(prefix, set()).add(target)
    # Many retired workspaces share a checkout. Cache only within this pass
    # so the pre-delete scan still reads the current origin.
    origin = lru_cache(maxsize=None)(_origin)
    skipped = Counter()
    for name, row in _records(root, skipped):
        if row is None:
            for target in clones.get(name, ()):
                claims[target].append((name, None))
            continue
        owner = row.get('name')
        owned = set(clones.get(name, ()))
        matches = owned.copy()
        if isinstance(owner, str):
            matches.update(clones.get(owner, ()))
        workspace = row.get('workspace')
        extra = row.get('worktrees', [])
        valid = (owner == name and eph.is_job_name(name, *config.EPHEMERAL_JOBS)
                 and eph.is_job_name(name, row.get('job')) and isinstance(workspace, str)
                 and Path(workspace).is_absolute() and Path(workspace).name == name
                 and isinstance(extra, list))
        for tree in [row, *(extra if isinstance(extra, list) else [])]:
            raw = tree.get('workspace') if isinstance(tree, dict) else None
            if not isinstance(raw, str) or not Path(raw).is_absolute():
                valid = False
                continue
            protect(Path(raw))
            matches.update(clones.get(Path(raw).name, ()))
            try:
                path = Path(raw).resolve()
                protect(path)
                matches.update(clones.get(path.name, ()))
                source = path if path.is_dir() else tree.get('worktree_of')
                if source and isinstance(source, (str, Path)) and Path(source).is_absolute():
                    key = _workspace_key(path, origin(Path(source)))
                    if key in claims:
                        matches.add(key)
                        if path.name == name:
                            owned.add(key)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, eph.Refused):
                skipped['workspace key unavailable'] += 1
        ended = row.get('ended_at')
        pid = row.get('pid')
        if not (valid and row.get('state') == eph.DONE and type(ended) in (float, int)
                and 0 < ended <= time.time() and (pid is None or
                type(pid) is int and 0 < pid < 2**31 and not eph._pid_alive(pid))):
            if not valid or row.get('state') not in (eph.LAUNCHING, eph.LIVE, eph.ENDING):
                skipped['invalid or unproven ended job'] += 1
            ended = None
        for target in matches:
            claims[target].append((name, ended if target in owned else None))
    if report:
        for reason, count in skipped.items():
            print(f'skipped {count} records: {reason}')
    for target in protected.intersection(claims):
        claims[target] = [('protected workspace', None)]
    return claims


def _processes():
    return (p for p in Path('/proc').iterdir() if p.name.isdecimal())


def _check_processes(path, ignored, counts=None):
    manager = event_cleanup.user_manager_pid()
    for process in _processes():
        try:
            owned = process.stat().st_uid == os.getuid()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if owned and (event_cleanup.is_user_manager(process, manager)
                      or event_cleanup.quiescent_process(process, manager)):
            continue
        # Check every visible link even when another one is private.
        unreadable = False
        try:
            for link in chain([process / 'exe', process / 'root'], event_cleanup.process_links(process)):
                if (process.name in ('self', str(os.getpid())) and link.parent.name == 'fd'
                        and int(link.name) in ignored):
                    continue
                try:
                    target = os.readlink(link).removesuffix(' (deleted)')
                except FileNotFoundError:
                    if link.parent.name != 'fd':
                        unreadable = True
                    continue
                except OSError:
                    unreadable = True
                    continue
                require(not fleet_storage.in_use(path, {target}), f'in use by {process}')
        except OSError:
            unreadable = True
        if unreadable:
            try:
                blocks = owned and event_cleanup.unreadable_blocks(process)
                # The PID may have exited while we were identifying its executable.
                process.stat()
            except (FileNotFoundError, ProcessLookupError):
                continue
            require(not blocks, f'unreadable process {process}')
            if counts is not None:
                counts['owned' if owned else 'foreign'].add(process.name)


@contextmanager
def _directory(name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _mount(fd):
    # Device alone cannot distinguish a bind mount of another tree.
    info = Path(f'/proc/self/fdinfo/{fd}').read_text()
    for line in info.splitlines():
        if line.startswith('mnt_id:'):
            return int(line.split()[1])
    raise eph.Refused('unknown mount')


def _entry(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def _signature(meta):
    # Listing can update atime, and unlinking a sibling name updates ctime.
    return (stat.S_IFMT(meta.st_mode), meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns)


def _walk(fd, mount, locks, held, snapshot, prefix=(), *, unlinked=None):
    remove = unlinked is not None
    names = os.listdir(fd)
    if remove:
        # Keep the lock visible to competing builders until its siblings are gone.
        names.sort(key=lambda name: name == '.cargo-lock')
    device = os.fstat(fd).st_dev
    require('.git' not in names, 'worktree')
    if not prefix:
        require('CACHEDIR.TAG' in names and stat.S_ISREG(_entry(fd, 'CACHEDIR.TAG').st_mode),
                'missing Cargo marker')
    for name in names:
        key = (*prefix, name)
        meta = _entry(fd, name)
        require(meta.st_dev == device, 'cross-device entry')
        if remove:
            previous = snapshot.get(key)
            require(previous is not None and _signature(previous) == _signature(meta)
                    and previous.st_nlink - unlinked[meta.st_ino] == meta.st_nlink,
                    'changed since inspection')
        else:
            snapshot[key] = meta
        if stat.S_ISDIR(meta.st_mode):
            with _directory(name, fd) as child:
                require(_signature(os.fstat(child)) == _signature(meta) and _mount(child) == mount, 'nested mount or swap')
                _walk(child, mount, locks, held, snapshot, key, unlinked=unlinked)
            if remove:
                require(os.path.samestat(meta, _entry(fd, name)), 'directory replaced')
                os.rmdir(name, dir_fd=fd)
        else:
            require(stat.S_ISREG(meta.st_mode), 'link or special file')
            if remove:
                os.unlink(name, dir_fd=fd)
                if meta.st_nlink > 1:
                    unlinked[meta.st_ino] += 1
            elif name == '.cargo-lock':
                lock = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                locks.callback(os.close, lock)
                require(_signature(os.fstat(lock)) == _signature(meta) and _mount(lock) == mount, 'lock replaced')
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.add(lock)


def _inspect(parent, path, claims, policy, *, counts=None, planned=None, first=False):
    require(len(claims) == 1, 'missing or ambiguous job')
    job, ended = claims[0]
    require(ended, f'{job} not proven ended')
    mount = _mount(parent)
    with ExitStack() as locks, _directory(path.name, parent) as fd:
        held = {fd}
        meta = os.fstat(fd)
        require(_mount(fd) == mount, 'target on another mount')
        snapshot = {}
        _walk(fd, mount, locks, held, snapshot)
        newest = max(m.st_mtime for m in [meta, *snapshot.values()])
        eligible = time.time() - max(ended, newest) - policy.build_idle_minutes * 60
        require(eligible > 0, 'recent write or job end')
        if first:
            require(eligible >= policy.build_stuck_minutes * 60, 'cleaner no longer overdue')
        blocks = {m.st_ino: m.st_blocks for m in chain([meta], snapshot.values())}
        row = dict(job=job, path=str(path), inode=meta.st_ino, eligible_seconds=int(eligible),
                   bytes=sum(blocks.values()) * 512)
        _check_processes(path, held, counts)
        require(_signature(meta) == _signature(_entry(parent, path.name)), 'target changed')
        if planned:
            require(all(row[k] == planned[k] for k in ('inode', 'job', 'bytes')), 'plan changed')
            _walk(fd, mount, locks, held, snapshot, unlinked=Counter())
            require(os.path.samestat(meta, _entry(parent, path.name)), 'target replaced')
            os.rmdir(path.name, dir_fd=parent)
        return row


def _free(policy, root, parent):
    reading = disk.read(policy, root)
    require(reading.state in (disk.LOW, disk.OK) and reading.free_gb is not None
            and math.isfinite(reading.free_gb) and reading.free_gb >= 0,
            'unknown free space or launch floor disabled')
    require(os.stat(reading.path).st_dev == os.fstat(parent).st_dev,
            'build root is not on the launch disk')
    return int(reading.free_gb * disk.GB)


def _append(fd, row):
    data = (json.dumps(dict(at=time.time(), **row)) + '\n').encode()
    require(os.write(fd, data) == len(data), 'incomplete audit write')
    os.fsync(fd)


def _apply(a, actor, tracker, policy, parent, plan, before):
    from . import cli

    root = Path(a.root)
    audit = root / 'reclaim-builds.jsonl'
    limit = (policy.disk_floor_gb + policy.build_headroom_gb) * disk.GB
    fd = os.open(audit, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    failed = False
    results = []
    with os.fdopen(fd, 'a'):
        meta = os.fstat(fd)
        eph._trusted_file(meta)
        require(stat.S_IMODE(meta.st_mode) == 0o600, 'unsafe audit permissions')
        _append(fd, dict(caller=actor, session=session_budget.current_session(root, actor)
                         or f'os-{os.getsid(0)}', item=a.item,
                         reason=a.reason, free_before=before, plan=plan))
        with _directory(root) as directory:
            os.fsync(directory)
        after = before
        stop = False
        started = False
        for entry in plan:
            path = Path(entry['path'])
            result = dict(path=str(path), job=entry['job'], bytes=entry['bytes'], freed=0)
            try:
                require(not stop, 'recovery stopped')
                with eph.lock(root):
                    claims = _claims(root, path.parent, [path.name], report=False)
                    current = _free(policy, root, parent)
                    if current >= (limit if started else policy.disk_floor_gb * disk.GB):
                        stop = True
                        raise eph.Refused('free space restored')
                    require(os.path.samestat(os.fstat(parent), path.parent.lstat()),
                            'build root changed')
                    if not started:
                        require(entry['eligible_seconds'] >= policy.build_stuck_minutes * 60,
                                'no remaining evidence of stalled cleaner')
                    _inspect(parent, path, claims[path.name], policy, planned=entry, first=not started)
                    started = True
                    result['status'] = 'removed'
            except (eph.Refused, BlockingIOError) as exc:
                result.update(status='skipped', reason=str(exc))
            except OSError as exc:
                failed = True
                result.update(status='failed', reason=str(exc))
            try:
                after = _free(policy, root, parent)
                if result['status'] == 'removed':
                    result['freed'] = max(0, after - current)
            except (OSError, eph.Refused):
                after = result['freed'] = None
                failed = stop = True
            results.append(result)
            print(json.dumps(result))
            _append(fd, result)
        body = (f'Build recovery by {actor}: {a.reason}\nFree bytes before {before}, after {after}\n'
                + '\n'.join(json.dumps(r) for r in results))
        _append(fd, dict(free_after=after, comment=body))
    print(f'free bytes before {before}, after {after}')
    try:
        cli._post_item_comment(tracker, a.item, body, actor)
    except Exception as exc:
        print(f'Comment unverified ({exc}). Check for a duplicate first. Save the last '
              f'comment field from {audit} as a text file and run '
              f'st work item comment {shlex.quote(a.item)} --file FILE', file=sys.stderr)
        return 1
    return int(failed)


def command(a):
    from . import cli

    try:
        root = Path(a.root)
        cfg, error = config.load_or_default(root)
        require(not error, error)
        policy = cfg.ephemeral
        actor = cli._spawn_actor(require_verified=policy.require_verified_identity)
        require(actor and not cli._spawn_inside(a, principal=actor), 'named non-job caller required')
        eph.authority(actor, lambda name: cli._registry(a).get(name).role, admit=eph.JOB_MANAGERS)
        require(a.reason.strip(), 'empty reason')
        tracker = cli._tracker(a)
        require(work_item.exact(tracker, a.item).status in item_status.NONTERMINAL,
                'nonterminal item required')
        builds = Path(policy.build_root)
        require(builds.is_absolute() and builds.parent != builds and builds.resolve(strict=True) == builds,
                'configure a real, dedicated ephemeral build_root')
        with _directory(builds) as parent:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = _free(policy, root, parent)
            require(before < policy.disk_floor_gb * disk.GB, 'free space at or above launch floor')
            print(f'free bytes {before}, floor {policy.disk_floor_gb * disk.GB}')
            plan = []
            counts = {'foreign': set(), 'owned': set()}
            for name, claims in _claims(root, builds, sorted(os.listdir(parent))).items():
                try:
                    plan.append(_inspect(parent, builds / name, claims, policy, counts=counts))
                except (eph.Refused, OSError) as exc:
                    print(f'skipped {name}: {exc}')
            for owner, pids in counts.items():
                if pids:
                    print(f'unreadable {owner} processes: {len(pids)}')
            plan.sort(key=lambda r: -r['eligible_seconds'])
            require(plan and plan[0]['eligible_seconds'] >= policy.build_stuck_minutes * 60,
                    f'no eligible target overdue by {policy.build_stuck_minutes} minutes')
            for entry in plan:
                print('plan', json.dumps(entry), flush=True)
            if a.apply:
                return _apply(a, actor, tracker, policy, parent, plan, before)
            return 0
    except Exception as exc:
        print(f'reclaim-builds refused: {exc}', file=sys.stderr)
        return 1
