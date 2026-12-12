"""Durable, fail-closed observations shared by ephemeral deletion paths."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


def _save(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def inspect(tree, run):
    """Unknown Git state is work until a later complete observation proves clean."""
    observations = {}
    for key, args in (
        ('dirty', ('status', '--porcelain', '--untracked-files=all')),
        ('unpushed', ('rev-list', 'HEAD', '--not', '--remotes')),
    ):
        result = run('-C', str(tree), *args)
        if result.returncode:
            raise ValueError(key + ' observation unavailable')
        observations[key] = bool(result.stdout.strip())
    # A linked worktree shares its repository's stash list; only a stash that
    # names this tree's branch is its work (aegis-wye3: 24 unrelated quipu
    # stashes held 758 ended eph trees, 270G).
    from .fleet_storage import own_stash
    stash = own_stash(Path(tree), run)
    if stash == 'stash unknown':
        raise ValueError('stashes observation unavailable')
    observations['stashes'] = stash == 'stash'
    return observations


def rescue(tree, owner, run):
    """Only push existing commits, through the ordinary publication policy."""
    from . import publication_text
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]*', owner):
        return 'refused: invalid rescue branch identity'
    branch = 'wt/rescue/' + owner

    def read(*args):
        result = run('-C', str(tree), *args)
        if result.returncode:
            raise ValueError('rescue Git read unavailable')
        return result.stdout.strip()

    head = read('rev-parse', 'HEAD')
    if not re.fullmatch(r'[a-f0-9]{40,64}', head):
        raise ValueError('rescue HEAD unavailable')
    urls = read('remote', 'get-url', '--push', '--all', 'origin').splitlines()
    if not urls:
        raise ValueError('rescue destination unavailable')

    def adapter(checkout, *args):
        result = run('-C', str(checkout), *args)
        return result.returncode, result.stdout

    publication_text.check_push(tree, urls, head, branch, run=adapter)
    # No force, no retries after an uncertain acknowledgement. Preserve locally
    # even after success: a rescue is evidence, never permission to delete.
    result = run('-C', str(tree), 'push', 'origin', head + ':refs/heads/' + branch)
    remote = read('ls-remote', '--heads', 'origin', 'refs/heads/' + branch)
    if remote.split() != [head, 'refs/heads/' + branch]:
        return 'UNKNOWN: rescue remote SHA unverified'
    return 'rescued' if result.returncode == 0 else 'rescued: verified after uncertain push'


def guard(root, owner, tree, *, run, rec=None, attempt_rescue=True, release=False):
    """Serialize rescue attempts and retain the path if receipts cannot be saved.

    `release` lets a verified rescue clear the refusal. Only an ended job's
    cleanup asks for it: its tree is never resumed in place, so once its
    commits are on the remote nothing unsynced is left to keep."""
    try:
        state = Path(root) / 'cleanup'
        state.mkdir(parents=True, exist_ok=True)
        # Lifecycle cleanup already holds its own lock; this lock is independent.
        with (state / 'preservation.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = state / 'preservation.json'
            data = json.loads(path.read_text()) if path.exists() else {
                'workspaces': {}, 'rescues': 0, 'refusals': 0}
            if (not isinstance(data['workspaces'], dict)
                    or any(type(data[k]) is not int or data[k] < 0 for k in ('rescues', 'refusals'))):
                raise ValueError('invalid preservation receipt')
            return _guard(root, owner, tree, run=run, rec=rec,
                          attempt_rescue=attempt_rescue, release=release, data=data)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 'workspace retained: preservation receipt UNKNOWN'


def _guard(root, owner, tree, *, run, rec, attempt_rescue, data, release=False):
    """Persist an observation before permitting deletion; return a refusal reason."""
    tree, root = Path(tree), Path(root)
    state = root / 'cleanup'
    state.mkdir(parents=True, exist_ok=True)
    rec = rec or {}
    repo = str(rec.get('repo') or rec.get('worktree_of') or tree)
    row = dict(job=owner, repo=repo, item=str(rec.get('item') or ''), path=str(tree),
               keeper=os.environ.get('ST_EPH_WORKSPACE_KEEPER', 'administrator'),
               checked=time.time(), rescue='', unknown=False)
    try:
        observed = inspect(tree, run)
        row.update(observed)
        reason = ', '.join(key for key, present in observed.items() if present)
        if reason and attempt_rescue and observed['unpushed']:
            try:
                head = run('-C', str(tree), 'rev-parse', 'HEAD')
                if head.returncode:
                    raise ValueError('rescue HEAD unavailable')
                row['head'] = head.stdout.strip()
                previous = data['workspaces'].get(json.dumps([owner, str(tree)]), {})
                if previous.get('head') == row['head'] and previous.get('rescue'):
                    row['rescue'] = previous['rescue']
                else:
                    row['rescue'] = rescue(tree, owner, run)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                row['rescue'] = 'refused or UNKNOWN: ' + str(error)
            # 2026-12-11 ended jobs kept every tree holding commits, rescued or
            # not, and the pool filled the disk. A verified push syncs the
            # commits; a fresh observation, not the push's word, must then
            # show nothing dirty, stashed or unpushed before the tree may go.
            if release and row['rescue'].startswith('rescued'):
                observed = inspect(tree, run)
                row.update(observed)
                reason = ', '.join(key for key, present in observed.items() if present)
                row['released'] = not reason
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        reason = 'Git state UNKNOWN: ' + str(error)
        row['unknown'] = True
    row['reason'] = reason
    key = json.dumps([owner, str(tree)])
    previous_head = data['workspaces'].get(key, {}).get('head')
    previous = data['workspaces'].get(key, {})
    if not row.get('head') and previous.get('head') and reason:
        row['head'], row['rescue'] = previous['head'], previous.get('rescue', '')
    data['workspaces'][key] = row
    data['refusals'] += bool(reason)
    data['rescues'] += (row['rescue'].startswith('rescued')
                        and previous_head != row.get('head'))
    _save(state / 'preservation.json', data)
    if reason:
        with (state / 'preservation-alerts.jsonl').open('a') as stream:
            stream.write(json.dumps(row) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
    return ('workspace retained: ' + reason) if reason else ''


def retire(root, owner, tree):
    """Retire freshness evidence only after the caller proves removal."""
    state = Path(root) / 'cleanup'
    with (state / 'preservation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = state / 'preservation.json'
        data = json.loads(path.read_text())
        row = data['workspaces'][json.dumps([owner, str(tree)])]
        row['deleted'] = time.time()
        _save(path, data)


def metrics(root):
    path = Path(root) / 'cleanup' / 'preservation.json'
    heartbeat = f'st_eph_workspace_preservation_timestamp_seconds {time.time()}\n'
    if not path.exists():
        return heartbeat
    try:
        data = json.loads(path.read_text())
        lines = [heartbeat.rstrip()]
        for row in data['workspaces'].values():
            if 'deleted' in row:
                continue
            labels = ','.join(k + '="' + str(row[k]).replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"') + '"'
                              for k in ('job', 'repo', 'item', 'path', 'keeper'))
            value = int(bool(row['reason']))
            lines.extend((f'st_eph_workspace_unpushed_work{{{labels}}} {value}',
                          f'st_eph_workspace_state_unknown{{{labels}}} {int(row["unknown"])}',
                          f'st_eph_workspace_checked_timestamp_seconds{{{labels}}} {row["checked"]}'))
        lines.extend((f'st_eph_workspace_rescues_total {int(data["rescues"])}',
                      f'st_eph_workspace_refusals_total {int(data["refusals"])}'))
        return '\n'.join(lines) + '\n'
    except (OSError, ValueError, KeyError, TypeError):
        return '# workspace preservation metrics UNKNOWN\n'
