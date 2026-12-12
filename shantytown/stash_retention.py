"""Prove kit-only stashes and retain their complete Git object graph before reap.

Stashes are repository-wide: never pop, drop or rewrite them from a job tree.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from . import event_cleanup, kit_projection, pr_preflight


def _git(tree, *args, run=event_cleanup.git):
    result = run('-C', tree, *args)
    if result.returncode:
        raise ValueError('stash proof unavailable: ' + args[0])
    return result.stdout


def _entries(tree, revision, run):
    raw = _git(tree, 'ls-tree', '-rz', revision, run=run)
    entries = {}
    for row in raw.split('\0'):
        if not row:
            continue
        metadata, name = row.split('\t', 1)
        mode, kind, oid = metadata.split()
        entries[name] = (mode, kind, oid)
    return entries


def _blob(tree, entry, run):
    mode, kind, oid = entry
    if kind != 'blob' or mode not in ('100644', '100755', '120000'):
        raise ValueError('stash contains unsupported entry')
    size = _git(tree, 'cat-file', '-s', oid, run=run)
    if int(size) > 4 * 1024 * 1024:
        raise ValueError('stash kit blob too large')
    # Preserve CRLF and other blob bytes; text-mode subprocesses translate them.
    result = subprocess.run(['git', '-C', str(tree), 'cat-file', 'blob', oid],
                            capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError('stash blob unavailable')
    return result.stdout


def kit_stashes(tree, run=event_cleanup.git):
    """This tree's own stash OIDs, only if every work/index/untracked delta is kit.

    Tracked instructions must differ solely within the existing tooling-block
    policy. Untracked files require an exact projection fingerprint, except
    mutable runtime ledgers. Filenames alone never bless tracked source changes.
    """
    # Only this tree's own stashes (fleet_storage.own_stashes): another
    # branch's stash in the shared repository is not this tree's work, stays
    # in the common repository when the tree goes, and must not pin it.
    from .fleet_storage import own_stashes
    oids = tuple(own_stashes(Path(tree), run))
    if not oids:
        return ()
    projected = kit_projection.read(tree)
    for oid in oids:
        parents = _git(tree, 'rev-list', '--parents', '-n', '1', oid, run=run).split()
        if len(parents) not in (3, 4) or parents[0] != oid:
            raise ValueError('stash topology uncertain')
        base = _entries(tree, parents[1], run)
        # Both the index parent and worktree commit must be kit-only.
        for revision in (parents[2], oid):
            current = _entries(tree, revision, run)
            for name in base.keys() | current.keys():
                old, new = base.get(name), current.get(name)
                if old == new:
                    continue
                if (name.encode() not in pr_preflight.KIT_INSTRUCTIONS or old is None
                        or new is None or old[0] != new[0] or old[0] not in ('100644', '100755')):
                    raise ValueError('stash contains source changes')
                before, after = (_blob(tree, entry, run).decode('utf-8') for entry in (old, new))
                if pr_preflight._without_tooling_block(before) != pr_preflight._without_tooling_block(after):
                    raise ValueError('stash instruction changed outside tooling block')
        if len(parents) == 4:
            for name, entry in _entries(tree, parents[3], run).items():
                parts = name.split('/')
                if any(part in ('', '.', '..') for part in parts):
                    raise ValueError('stash path uncertain')
                content = _blob(tree, entry, run)
                if parts[0] in kit_projection.RUNTIME_DIRS:
                    continue
                actual = ({'link': content.decode('utf-8')} if entry[0] == '120000' else
                          {'sha256': hashlib.sha256(content).hexdigest()})
                if projected.get(name) != actual:
                    raise ValueError('stash contains unproven untracked output')
    return oids


def _private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('stash retention directory is not private')


def _regular(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError('stash retention file is unsafe')


def _verify(bundle, receipt, expected, scratch):
    _regular(bundle)
    _regular(receipt)
    saved = json.loads(receipt.read_text())
    if saved != dict(expected, sha256=hashlib.sha256(bundle.read_bytes()).hexdigest()):
        raise ValueError('stash bundle receipt mismatch')
    # A fresh repository has no source objects: verify self-contained recovery.
    _git(scratch, 'init', '--bare', '--quiet')
    _git(scratch, 'bundle', 'verify', str(bundle))
    refs = _git(scratch, 'bundle', 'list-heads', str(bundle)).splitlines()
    if sorted(refs) != sorted(f'{oid} refs/retained/{n}' for n, oid in enumerate(expected['stashes'])):
        raise ValueError('stash bundle refs mismatch')
    _git(scratch, 'fetch', '--quiet', str(bundle), '+refs/retained/*:refs/retained/*')
    for oid in expected['stashes']:
        _git(scratch, 'cat-file', '-e', oid + '^{commit}')
        _git(scratch, 'fsck', '--full', '--no-dangling', oid)


def retain_stashes(root, tree, oids):
    """Durably publish and independently verify a private, standalone bundle.

    This never writes a ref in the source repo. Failure keeps the candidate.
    Existing retained artifacts are verified rather than overwritten.
    """
    if not oids:
        return None
    common = _git(tree, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()
    expected = dict(version=1, common=common, stashes=list(oids))
    key = hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()
    root = Path(root)
    if not event_cleanup.real_directory(root):
        raise ValueError('stash retention root uncertain')
    state = root / 'retained-stashes'
    _private_directory(state)
    directory = state / key
    _private_directory(directory)
    bundle, receipt = directory / 'stashes.bundle', directory / 'receipt.json'
    with tempfile.TemporaryDirectory(prefix='.prepare-', dir=directory) as temp:
        temp = Path(temp)
        if not bundle.exists() and not bundle.is_symlink() and not receipt.exists() and not receipt.is_symlink():
            staging = temp / 'objects.git'
            staging.mkdir()
            _git(staging, 'init', '--bare', '--quiet')
            for n, oid in enumerate(oids):
                _git(staging, 'fetch', '--quiet', '--no-write-fetch-head', str(tree),
                     f'{oid}:refs/retained/{n}')
            prepared = temp / 'stashes.bundle'
            _git(staging, 'bundle', 'create', str(prepared), '--all')
            prepared.chmod(0o600)
            body = dict(expected, sha256=hashlib.sha256(prepared.read_bytes()).hexdigest())
            metadata = temp / 'receipt.json'
            metadata.write_text(json.dumps(body, sort_keys=True) + '\n')
            metadata.chmod(0o600)
            for path in (prepared, metadata):
                with path.open('rb') as stream:
                    os.fsync(stream.fileno())
            # Exclusive publication: never overwrite somebody else's retained proof.
            for source, destination in ((prepared, bundle), (metadata, receipt)):
                os.link(source, destination)
                source.unlink()
            for parent in (directory, state, root):
                fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        verification = temp / 'verify.git'
        verification.mkdir()
        _verify(bundle, receipt, expected, verification)
    if kit_stashes(tree) != oids:
        raise ValueError('stash changed during retention')
    return str(bundle)
