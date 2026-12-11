"""Explicit retention of duplicate transcripts and terminal-job catalog files.

Arming: agent-invoked. No capture hook, scheduler or automatic deletion.
Reference snapshots are a deployment input: incomplete/stale coverage keeps all.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
import re
from pathlib import Path
import stat
import time
from urllib.parse import unquote


class Refused(ValueError):
    pass


def identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise Refused('not an owned, single-link regular file')
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def physical(path):
    """Reject links in every component, including the caller's state-root."""
    path = Path(path).absolute()
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if not stat.S_ISDIR(current.lstat().st_mode):
            raise Refused('non-physical directory')
    return path


def digest(path):
    before = identity(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != before[:2]:
            raise Refused('file changed before read')
        value = hashlib.file_digest(stream, 'sha256').hexdigest()
    if identity(path) != before:
        raise Refused('file changed during read')
    return value


def references(snapshot, root, now):
    """A bounded complete export must include open-item comments and anchors.

    This module never treats a title-only list or a failed page as no citations.
    The export is deliberately supplied rather than silently choosing a tracker.
    """
    if not isinstance(snapshot, dict):
        raise Refused('reference coverage unknown')
    captured = snapshot.get('captured_at')
    if (snapshot.get('schema') != 'shantytown-retention-references/v1'
            or snapshot.get('complete') is not True
            or snapshot.get('state_root') != str(root)
            or not isinstance(captured, (int, float)) or isinstance(captured, bool)
            or not math.isfinite(captured) or not 0 <= now - captured <= 60):
        raise Refused('reference export incomplete, stale or wrong root')
    text, agents = [], set()
    for key in ('open_items', 'anchors'):
        rows = snapshot.get(key)
        if not isinstance(rows, list):
            raise Refused('reference export lacks items or anchors')
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                    or not isinstance(row.get('text'), str)):
                raise Refused('reference export lacks full text')
            if key == 'anchors':
                agent = row.get('agent')
                if not isinstance(agent, str) or not agent:
                    raise Refused('anchor agent unknown')
                agents.add(agent)
            text.append(row['text'])
    return unquote('\n'.join(text)), agents


def cited(row, root, text):
    path, source = Path(row['path']), Path(row['source'])
    tokens = {row['agent'], str(path), str(source), path.name, path.stem,
              str(path.relative_to(root))}
    tokens.update(str(parent) for parent in path.parents if parent.is_relative_to(root))
    # References often cite the session UUID rather than its dated rollout name.
    tokens.update(re.findall(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', path.name))
    return any(token not in ('', '.') and token in text for token in tokens)


def _manifest(root):
    path = root / 'history/manifest.tsv'
    if not path.exists():
        return {}
    identity(path)
    result = {}
    for line in path.read_text().splitlines():
        cols = line.split('\t')
        if len(cols) != 6:
            raise Refused('history manifest incomplete')
        _, agent, _, base, _, source = cols
        result[agent, base] = source
    return result


def inventory(root):
    """Only exact known leaves; custody archives and runtime state stay out."""
    sources = _manifest(root)
    for kind, directory in [('transcript', 'history'), ('scrubbed', 'history-scrubbed')]:
        parent = root / directory
        if not parent.exists():
            continue
        physical(parent)
        for agent in sorted(parent.iterdir()):
            if agent.name == 'codex' or not agent.is_dir() or agent.is_symlink():
                continue
            physical(agent)
            for path in sorted(agent.glob('*.jsonl')):
                source = (Path(sources.get((agent.name, path.name), '')) if kind == 'transcript'
                          else root / 'history' / agent.name / path.name)
                yield agent.name, kind, path, source
    parent = root / 'settings/codex'
    if not parent.exists():
        return
    physical(parent)
    from .ephemeral import is_ephemeral_name
    for home in sorted(parent.glob('agent-eph-*')):
        agent = home.name.removeprefix('agent-')
        if not is_ephemeral_name(agent):
            continue
        catalog = home / 'cache/remote_plugin_catalog'
        if not catalog.exists() or catalog.is_symlink():
            continue
        physical(catalog)
        # No sessions, credentials, plugin installs, SQLite or entire homes.
        for directory, dirs, files in os.walk(catalog, followlinks=False):
            physical(Path(directory))
            dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()]
            for name in sorted(files):
                if name.startswith('.history-publish-') and name.endswith('.lock'):
                    continue
                yield agent, 'catalog', Path(directory) / name, home


def rebuildable(root, row, observe):
    path, source, kind = Path(row['path']), Path(row['source']), row['kind']
    physical(path.parent)
    if kind == 'catalog':
        from .ephemeral import _path as record_path
        from .ephemeral_codex_retention import held
        card = root / 'crew' / (row['agent'] + '.json')
        if card.exists() or card.is_symlink():
            raise Refused('crew card still present')
        ledger = record_path(root, row['agent'])
        physical(ledger.parent)
        identity(ledger)
        rec = json.loads(ledger.read_text())
        if rec.get('name') != row['agent'] or rec.get('state') != 'done' or rec.get('harness') != 'codex':
            raise Refused('terminal Codex job unproven')
        if held(source, observe()):
            raise Refused('live catalog holder')
        return
    if not source.is_absolute() or source == path:
        raise Refused('source unknown')
    physical(source.parent)
    identity(source)
    if kind == 'transcript' and digest(source) != digest(path):
        raise Refused('source differs; archive is custody evidence')
    # Scrubbed copies are rebuildable only from an owned physical raw archive.


def plan(root, snapshot, *, now=None, max_age_days=30, max_bytes=2 * 1024**3, observe=None):
    root = physical(root)
    now = time.time() if now is None else now
    if (not math.isfinite(max_age_days) or max_age_days < 0
            or type(max_bytes) is not int or max_bytes < 0):
        raise Refused('invalid age or size cap')
    from .ephemeral_codex_retention import readers
    from .codex_retention import Refused as CustodyRefused
    observe = readers if observe is None else observe
    rows = []
    try:
        text, anchored = references(snapshot, root, now)
        coverage = 'complete'
    except Refused:
        text, anchored, coverage = '', set(), 'unknown'
    for agent, kind, path, source in inventory(root):
        row = dict(agent=agent, kind=kind, path=str(path), source=str(source), action='keep')
        try:
            before = identity(path)
            info = path.lstat()
            row.update(identity=before, bytes=info.st_size, mtime=info.st_mtime)
            if coverage != 'complete':
                raise Refused('reference coverage unknown')
            # Matching both leaves also protects raw/scrubbed counterparts.
            if agent in anchored or cited(row, root, text):
                raise Refused('open-item or anchor reference')
            rebuildable(root, row, observe)
            row['reason'] = 'eligible'
        except (OSError, ValueError, CustodyRefused) as error:
            row['reason'] = str(error) if isinstance(error, Refused) else 'custody unknown'
        rows.append(row)
    groups = defaultdict(list)
    for row in rows:
        if 'mtime' in row:
            groups[row['agent'], row['kind']].append(row)
    for group in groups.values():
        newest = max(group, key=lambda r: (r['mtime'], r['path']))
        newest['reason'] = 'newest per agent and kind'
    total = sum(r.get('bytes', 0) for r in rows)
    remaining = total
    for row in sorted(rows, key=lambda r: (r.get('mtime', now), r['path'])):
        if row['reason'] != 'eligible':
            continue
        old = now - row['mtime'] >= max_age_days * 86400
        if old or remaining > max_bytes:
            row.update(action='would-remove', reason='age' if old else 'size')
            remaining -= row['bytes']
    return dict(mode='dry-run', coverage=coverage, total_bytes=total, retained_bytes=remaining,
                reclaimable_bytes=total-remaining, cap_bytes=max_bytes,
                over_cap_bytes=max(0, remaining-max_bytes), files=rows)


@contextmanager
def parent_fd(path):
    """Anchor unlink to a physical directory, never a substituted path prefix."""
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def apply(root, reference_reader, *, max_age_days=30, max_bytes=2 * 1024**3, observe=None):
    """Explicit owner invocation only; refresh references and custody per leaf.

    Deployment must provide a fresh, complete export, not a bounded item list.
    A refusal can follow earlier removals; the report preserves each outcome.
    """
    from .ephemeral import lock
    from .ephemeral_codex_retention import readers
    from .codex_retention import Refused as CustodyRefused
    observe = readers if observe is None else observe
    root = physical(root)
    ledger = root / 'ephemeral'
    if ledger.exists() or ledger.is_symlink():
        physical(ledger)
        lock_path = ledger / '.lock'
        if lock_path.exists() or lock_path.is_symlink():
            identity(lock_path)
    with lock(root):
        report = plan(root, reference_reader(), max_age_days=max_age_days,
                      max_bytes=max_bytes, observe=observe)
        if report['coverage'] != 'complete':
            raise Refused('reference coverage unknown; nothing removed')
        report['mode'] = 'apply'
        report['removed_bytes'] = 0
        for row in report['files']:
            if row['action'] != 'would-remove':
                continue
            path = Path(row['path'])
            try:
                # Share the capture/scrub publisher lock for transcript leaves.
                key = hashlib.sha256(path.name.encode()).hexdigest()
                with parent_fd(path) as directory:
                    name = '.history-publish-' + key + '.lock'
                    fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
                                 dir_fd=directory)
                    try:
                        info = os.fstat(fd)
                        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                                or info.st_mode & 0o077 or info.st_nlink != 1):
                            raise Refused('unsafe retention/publication lock')
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        current = plan(root, reference_reader(), max_age_days=max_age_days,
                                       max_bytes=max_bytes, observe=observe)
                        match = next((r for r in current['files'] if r['path'] == row['path']), None)
                        if (current['coverage'] != 'complete' or match is None
                                or match['action'] != 'would-remove'
                                or match.get('identity') != row.get('identity')):
                            raise Refused('inventory, references or custody changed')
                        # A complete fresh reference read is required again after hashing.
                        text, anchored = references(reference_reader(), root, time.time())
                        if row['agent'] in anchored or cited(row, root, text):
                            raise Refused('new open-item or anchor reference')
                        rebuildable(root, row, observe)
                        metadata = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                        actual = (metadata.st_dev, metadata.st_ino, metadata.st_size,
                                  metadata.st_mtime_ns, metadata.st_ctime_ns)
                        if actual != row['identity'] or identity(path) != actual:
                            raise Refused('candidate changed before unlink')
                        os.unlink(path.name, dir_fd=directory)
                        os.fsync(directory)
                        row['action'] = 'removed'
                        report['removed_bytes'] += row['bytes']
                    finally:
                        os.close(fd)
            except (OSError, ValueError, CustodyRefused) as error:
                row.update(action='kept', reason=str(error) if isinstance(error, Refused)
                           else 'custody or lock changed')
        report['retained_bytes'] = report['total_bytes'] - report['removed_bytes']
        report['over_cap_bytes'] = max(0, report['retained_bytes'] - max_bytes)
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-root', type=Path, required=True)
    parser.add_argument('--references', type=Path, help='complete open-item/comment and anchor export, <=60s old')
    parser.add_argument('--max-age-days', type=float, default=30)
    parser.add_argument('--max-bytes', type=int, default=2 * 1024**3)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true', help='report only (the default)')
    modes.add_argument('--apply', action='store_true', help='explicitly remove admitted leaves')
    args = parser.parse_args(argv)
    try:
        def read_references():
            return json.loads(args.references.read_text()) if args.references else None
        if args.apply:
            result = apply(args.state_root, read_references, max_age_days=args.max_age_days,
                           max_bytes=args.max_bytes)
        else:
            result = plan(args.state_root, read_references(), max_age_days=args.max_age_days,
                          max_bytes=args.max_bytes)
        print(json.dumps(result, indent=2))
        return 0 if result['coverage'] == 'complete' else 2
    except (OSError, ValueError) as error:
        print(json.dumps({'error': type(error).__name__, 'coverage': 'unknown'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
