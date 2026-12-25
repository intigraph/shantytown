"""Private terminal submission evidence; the locked ephemeral reaper owns pruning.

# arming: library; existing ephemeral reaper, including its dry-run inventory.
"""
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess

from . import job_names

MAX_AGE = 7 * 86400
MAX_COUNT = 256
MAX_BYTES = 16 * 1024 * 1024
TRACE = re.compile(rf'({job_names.ANY})\.submission-[0-9a-f]{{32}}\.jsonl\Z')


def pane_snapshot(panes):
    """One census on the configured pane adapter, never one subprocess per trace."""
    command = getattr(panes, '_cmd', None)
    if not callable(command):
        return lambda _: None
    try:
        result = subprocess.run(command('list-panes', '-a', '-F',
            '#{pane_id}\t#{session_name}\t#{pane_dead}'),
            capture_output=True, text=True, timeout=2)
        if result.returncode:
            return lambda _: None
        rows = [line.split('\t') for line in result.stdout.splitlines()]
        if any(len(row) != 3 or row[2] not in ('0', '1') for row in rows):
            return lambda _: None
        living = {name for pane, session, dead in rows if dead == '0' for name in (pane, session)}
        return lambda name: name in living
    except (OSError, subprocess.SubprocessError):
        return lambda _: None


def _private(info):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _record(directory, job):
    fd = os.open(job + '.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                 dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o002):
            raise ValueError('unsafe job ledger')
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('job ledger exceeds bound')
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get('name') != job:
        raise ValueError('job identity unknown')
    return value


def _custody(directory, name, job, pane_alive, now):
    try:
        os.stat(name + '.retain', dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        return 'explicit-retention', None
    record = _record(directory, job)
    if record.get('state') != 'done':
        return 'active-or-inflight', None
    if 'submission_unverified' in record or record.get('retain_submission_traces'):
        return 'incident-retained', None
    from .terminal_verification import finalized
    if not finalized(record):
        return 'final-verification-pending', None
    stamps = [record.get(key) for key in ('ended_at', 'torn_down_at')]
    if any(type(v) not in (float, int) or not math.isfinite(v) or not 0 < v <= now
           for v in stamps):
        return 'teardown-unknown', None
    try:
        alive = pane_alive('st-' + job)
    except Exception:
        return 'pane-live-or-unknown', None
    if alive is not False:
        return 'pane-live-or-unknown', None
    return None, max(stamps)


def prune(root, *, pane_alive, now, dry_run=True, max_age=MAX_AGE,
          max_count=MAX_COUNT, max_bytes=MAX_BYTES):
    """Caller holds ephemeral.lock; inspect exact names, never follow trace links.

    Limits are targets: protected evidence may exceed them and is reported loud.
    No JSONL contents enter memory or output. A dry run changes no file or mtime.
    """
    if (not math.isfinite(now) or now <= 0 or not math.isfinite(max_age) or max_age < 0
            or type(max_count) is not int or max_count < 0
            or type(max_bytes) is not int or max_bytes < 0):
        raise ValueError('invalid retention bounds')
    report = dict(before={'count': 0, 'bytes': 0}, after={'count': 0, 'bytes': 0},
                  protected={'count': 0, 'bytes': 0}, reasons={}, planned=[], removed=[],
                  skipped_nonregular=0, dry_run=dry_run)
    try:
        directory = os.open(Path(root) / 'ephemeral', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return dict(report, over_limit=False)
    try:
        parent = os.fstat(directory)
        # Existing crew directories/ledgers are group-shared; trace content
        # itself must remain owner-only. World-writable custody is refused.
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o002:
            raise ValueError('unsafe trace directory')
        eligible = []
        for name in sorted(os.listdir(directory)):
            match = TRACE.fullmatch(name)
            if match is None:
                continue
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                report['skipped_nonregular'] += 1
                continue
            report['before']['count'] += 1
            report['before']['bytes'] += info.st_size
            reason = None
            try:
                if not _private(info) or not math.isfinite(info.st_mtime) or info.st_mtime > now:
                    reason = 'unsafe-or-future-trace'
                else:
                    reason, ended = _custody(directory, name, match[1], pane_alive, now)
            except (OSError, ValueError, TypeError):
                reason = 'custody-unknown'
            if reason:
                report['protected']['count'] += 1
                report['protected']['bytes'] += info.st_size
                report['reasons'][reason] = report['reasons'].get(reason, 0) + 1
            else:
                eligible.append((max(info.st_mtime, ended), name, match[1], info))
        remaining = dict(report['before'])
        for stamp, name, job, info in sorted(eligible):
            if (now - stamp <= max_age and remaining['count'] <= max_count
                    and remaining['bytes'] <= max_bytes):
                continue
            report['planned'].append(name)
            # Recheck custody and inode under the ledger lock immediately before
            # unlinking through the pinned directory descriptor. A changed input
            # is retained; uncertainty never becomes permission to prune it.
            try:
                reason, _ = _custody(directory, name, job, pane_alive, now)
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not _private(current) or _identity(current) != _identity(info) or reason:
                    raise ValueError('trace changed during inventory')
                if not dry_run:
                    os.unlink(name, dir_fd=directory)
                    report['removed'].append(name)
                remaining['count'] -= 1
                remaining['bytes'] -= info.st_size
            except (OSError, ValueError, TypeError):
                report['protected']['count'] += 1
                report['protected']['bytes'] += info.st_size
                report['reasons']['changed-or-unknown'] = report['reasons'].get('changed-or-unknown', 0) + 1
        report['after'] = remaining
        report['over_limit'] = remaining['count'] > max_count or remaining['bytes'] > max_bytes
        return report
    finally:
        os.close(directory)


def summary(report):
    before, after, kept = report['before'], report['after'], report['protected']
    action = 'would prune' if report['dry_run'] else 'pruned'
    count = before['count'] - after['count']
    return (f"submission traces: {action} {count}; count {before['count']} -> {after['count']}; "
            f"bytes {before['bytes']} -> {after['bytes']}; protected {kept['count']}/"
            f"{kept['bytes']} bytes; over_limit={report['over_limit']}; "
            f"nonregular={report['skipped_nonregular']}; reasons={report['reasons']}")
