"""Durable, fail-closed observations shared by ephemeral deletion paths."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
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
    from .event_cleanup import projected_instructions
    observations = {}
    for key, args in (
        ('dirty', ('status', '--porcelain', '-z', '--untracked-files=all')),
        ('unpushed', ('rev-list', 'HEAD', '--not', '--remotes')),
    ):
        result = run('-C', str(tree), *args)
        if result.returncode:
            raise ValueError(key + ' observation unavailable')
        records = [r for r in result.stdout.split('\0') if r.strip()]
        # Provisioning's own instruction files are kit, not work: alone they
        # held clean ended trees as dirty, with nothing to archive or rescue.
        if key == 'dirty':
            records = [r for r in records if not projected_instructions(tree, r)]
        observations[key] = bool(records)
    # A linked worktree shares its repository's stash list; only a stash that
    # names this tree's branch is its work (aegis-wye3: 24 unrelated quipu
    # stashes held 758 ended eph trees, 270G).
    from .fleet_storage import own_stash
    stash = own_stash(Path(tree), run)
    if stash == 'stash unknown':
        raise ValueError('stashes observation unavailable')
    observations['stashes'] = stash == 'stash'
    return observations


def rescue(tree, owner, run, *, root=None):
    """Only push existing commits, through the ordinary publication policy."""
    from . import job_caller, publication_text
    if why := job_caller.refusal(root, 'push a rescue branch', owner=owner, trees=(tree,)):
        return 'refused: ' + why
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


# D3 (aegis-wye3, dearing): at an ended job, untracked files under this size are
# archived and every untracked file is then dropped; tracked or unpushed work
# still blocks. The archive stays on this host (never pushed: a public remote
# would receive bytes no identifier guard has read).
UNTRACKED_KEEP_BYTES = 100 * 1024 * 1024
ARCHIVE_ROOT_ENV = 'ST_RESCUE_ARCHIVE_ROOT'
ARCHIVE_DIR = '.rescue-archives'
ARCHIVE_TTL_S = 7 * 24 * 3600


def untracked_only(tree, run):
    """Untracked (not ignored) files when they are the ONLY change, else None."""
    tracked = run('-C', str(tree), 'status', '--porcelain', '--untracked-files=no')
    if tracked.returncode or tracked.stdout.strip():
        return None
    listing = run('-C', str(tree), 'ls-files', '-z', '--others', '--exclude-standard')
    if listing.returncode:
        return None
    return [p for p in listing.stdout.split('\0') if p]


def _kit(rel):
    """st's launcher kit (provisioning output): dropped, never archived, and a
    kit-only tree keeps its existing disposition."""
    from .ephemeral import KIT_PATHS
    from .kit_projection import RECEIPT
    return rel == RECEIPT or rel.split('/', 1)[0] in KIT_PATHS


def archive_untracked(root, owner, tree, files, run):
    """Tar files under UNTRACKED_KEEP_BYTES, note the archive on HEAD (local
    notes ref), then remove every untracked file. Returns a receipt dict."""
    import hashlib
    import tarfile
    tree = Path(tree)
    # Beside the job trees, on the same storage: never the st root's disk.
    base = Path(os.environ.get(ARCHIVE_ROOT_ENV) or (tree.parent.parent / ARCHIVE_DIR)) / owner
    base.mkdir(parents=True, exist_ok=True)
    try:
        from . import fleet_storage
        if fleet_storage.read_record(root, base) is None:
            fleet_storage.register(root, base, owner=owner.lower(), kind='crew-scratch',
                                   ttl_s=ARCHIVE_TTL_S, source='created')
    except (ValueError, OSError):
        pass  # unregistered is kept, never reaped: the safe failure
    target = base / f'{owner}-{int(time.time())}.tar.gz'
    kept, dropped = [], []
    with tarfile.open(target, 'w:gz') as tar:
        for rel in files:
            p = tree / rel
            if p.is_symlink() or not p.is_file():
                dropped.append(rel)
                continue
            if not _kit(rel) and p.stat().st_size < UNTRACKED_KEEP_BYTES:
                tar.add(p, arcname=rel, recursive=False)
                kept.append(rel)
            else:
                dropped.append(rel)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    note = json.dumps(dict(archive=str(target), sha256=digest, kept=len(kept),
                           dropped=dropped[:50]), sort_keys=True)
    # Cleanup runs unattended, including on hosts without an operator Git identity.
    noted = run('-C', str(tree), '-c', 'user.name=shantytown',
                '-c', 'user.email=shantytown@localhost',
                'notes', '--ref=rescue', 'append', '-m', note, 'HEAD')
    if noted.returncode:
        raise ValueError('rescue note not written')
    for rel in files:
        p = tree / rel
        if p.is_file() or p.is_symlink():
            p.unlink()
    for folder in sorted({(tree / rel).parent for rel in files}, key=lambda d: -len(d.parts)):
        while folder != tree and folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
            folder = folder.parent
    return dict(archive=str(target), sha256=digest, kept=len(kept), dropped=len(dropped))


def _may_push(root, owner, rec):
    """A read-only job's commits are kept, never pushed to a rescue branch.

    Several sweeps reach a tree without its record, so the ledger is asked. An
    unreadable record keeps the tree local."""
    from . import ephemeral as eph
    if not eph.is_ephemeral_name(owner):
        return True
    try:
        return not any((row or {}).get('read_only') for row in (rec, eph.read(root, owner)))
    except (OSError, ValueError, eph.Refused):
        return False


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
    # A deletion path's own observation; the exporter's re-checks move only
    # `checked`, so this names which owner last held the tree.
    row['guarded'] = row['checked']
    try:
        observed = inspect(tree, run)
        row.update(observed)
        reason = ', '.join(key for key, present in observed.items() if present)
        if reason and attempt_rescue and observed['unpushed'] and _may_push(root, owner, rec):
            try:
                head = run('-C', str(tree), 'rev-parse', 'HEAD')
                if head.returncode:
                    raise ValueError('rescue HEAD unavailable')
                row['head'] = head.stdout.strip()
                previous = data['workspaces'].get(json.dumps([owner, str(tree)]), {})
                if previous.get('head') == row['head'] and previous.get('rescue'):
                    row['rescue'] = previous['rescue']
                else:
                    row['rescue'] = rescue(tree, owner, run, root=root)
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
        if (reason and release and attempt_rescue and observed['dirty']
                and not observed['unpushed'] and not observed['stashes']):
            files = untracked_only(tree, run)
            # A link among them is never followed or removed: the tree stays.
            from .ephemeral import INSTRUCTION_FILES
            from .event_cleanup import projected_instructions
            from .kit_projection import RECEIPT
            # The archive drops kit paths. A second untracked file must
            # never turn an unverified instruction edit into disposable kit.
            if (files and not any((tree / f).is_symlink() for f in files)
                    and all(projected_instructions(tree, '?? ' + f) for f in files
                            if f in (*INSTRUCTION_FILES, RECEIPT))
                    and any(not _kit(f) for f in files)):
                row['untracked_archive'] = archive_untracked(root, owner, tree, files, run)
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


# Rows were written only when a deletion path ran, and never again: 2026-12-17
# the gauge exported 2,102 series, 1,108 "unpushed", of which 1,810 paths were
# already gone and 109 were clean. Only 172 held work. The sweep now
# re-observes each retained row so the gauge tracks the disk, not history.
REFRESH_BUDGET_S = 30
REFRESH_MIN_AGE_S = 300
TOMBSTONE_TTL_S = 24 * 3600


def _gone(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


def _bounded_git(remaining):
    """Git whose timeout is the refresh budget still left. Each call's own 30 s
    timeout let one hung row on stale storage run about 150 s past the budget."""
    def run(*args):
        left = remaining()
        if left <= 0:
            raise subprocess.TimeoutExpired(['git', *map(str, args)], 0)
        # The timeout kills git with SIGKILL. A plain `git status` holds the
        # optional index.lock while it lists untracked files, so each kill left
        # a lock that refused the next write in that tree (aegis-xk2).
        return subprocess.run(['git', '--no-optional-locks', *map(str, args)],
                              capture_output=True, text=True, timeout=left)
    return run


def refresh(root, *, run=None, now=None, budget_s=REFRESH_BUDGET_S,
            min_age_s=REFRESH_MIN_AGE_S, clock=time.monotonic):
    """Re-observe retained rows, oldest first, within a time budget.

    A row whose path is gone or proven clean is tombstoned, so its series stops.
    Retirement is never permission to delete: every removal path re-guards.
    A row not reached keeps its old timestamp and ages into UNKNOWN."""
    started = clock()
    if run is None:
        run = _bounded_git(lambda: budget_s - (clock() - started))
    now = time.time() if now is None else now
    state = Path(root) / 'cleanup'
    path = state / 'preservation.json'
    if not path.exists():
        return {}
    with (state / 'preservation.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {}
        snapshot = json.loads(path.read_text())['workspaces']
    due = sorted(((key, row) for key, row in snapshot.items()
                  if ('deleted' not in row
                      or row.get('retired') in ('path gone', 'proven clean'))
                  and now - row.get('checked', 0) >= min_age_s),
                 key=lambda item: item[1].get('checked', 0))
    observed = {}
    for key, row in due:
        if clock() - started >= budget_s:
            break
        try:
            if _gone(row['path']):
                # Gone stays gone; a tombstone whose path is back (storage
                # remounted) is observed again like any retained row.
                if 'deleted' not in row:
                    observed[key] = ('gone', None)
                continue
            observed[key] = ('seen', inspect(row['path'], run))
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            observed[key] = ('unknown', str(error))
    counts = dict(gone=0, clean=0, work=0, unknown=0, pruned=0, superseded=0)
    with (state / 'preservation.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {}
        data = json.loads(path.read_text())
        rows = data['workspaces']
        for key, (kind, value) in observed.items():
            row = rows.get(key)
            # A guard that wrote meanwhile holds the newer observation.
            if row != snapshot[key]:
                continue
            tombstone = row.pop('deleted', None), row.pop('retired', None)
            # Legacy rows only recorded ownership in their first check.
            row.setdefault('guarded', row.get('checked', 0))
            row['checked'] = now
            if kind == 'gone':
                row.update(deleted=now, retired='path gone')
                counts['gone'] += 1
            elif kind == 'unknown':
                row.update(unknown=True, reason='Git state UNKNOWN: ' + value)
                counts['unknown'] += 1
            else:
                row.update(value, unknown=False)
                row['reason'] = ', '.join(k for k, present in value.items() if present)
                if row['reason']:
                    counts['work'] += 1
                else:
                    # A tombstone that is still clean keeps its first time, or
                    # re-checking it would keep it from ever being pruned.
                    row.update(deleted=tombstone[0] or now, retired='proven clean')
                    counts['clean'] += 1
        # One series per path: an older owner's row for the same tree is history.
        newest = {}
        guarded = lambda row: row.get('guarded', row.get('checked', 0))
        for key, row in rows.items():
            if 'deleted' not in row:
                other = newest.get(row['path'])
                if other is None or guarded(rows[other]) < guarded(row):
                    newest[row['path']] = key
        for key, row in rows.items():
            if 'deleted' not in row and newest[row['path']] != key:
                row.update(deleted=now, retired='superseded')
                counts['superseded'] += 1
        for key in [k for k, row in rows.items()
                    if 'deleted' in row and now - row['deleted'] >= TOMBSTONE_TTL_S]:
            del rows[key]
            counts['pruned'] += 1
        _save(path, data)
    return counts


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


def sweep(root, *, budget_s=REFRESH_BUDGET_S):
    """Bound even filesystem probes on a stalled workspace mount."""
    deadline = time.monotonic() + budget_s
    worker = subprocess.Popen(
        [sys.executable, '-m', 'shantytown.workspace_preservation', str(root), str(deadline)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        return worker.wait(timeout=max(0, deadline - time.monotonic())) == 0
    except subprocess.TimeoutExpired:
        # A process in uninterruptible I/O may not reap immediately after SIGKILL.
        worker.kill()
        try:
            worker.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            pass
        return False


def _sweep_worker(root, deadline):
    from .ephemeral import worktree_metrics

    # Reserve time to persist completed observations before the outer deadline.
    refresh(root, budget_s=max(0, deadline - time.monotonic() - 1))
    state = root / 'cleanup'
    state.mkdir(parents=True, exist_ok=True)
    _save(state / 'worktree-counts.json', dict(checked=time.time(), body=worktree_metrics(root)))


if __name__ == '__main__':
    _sweep_worker(Path(sys.argv[1]), float(sys.argv[2]))
