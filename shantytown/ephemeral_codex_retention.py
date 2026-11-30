"""Terminal job home custody, separate from opt-in role package retention.

# arming: library; terminal teardown and the existing fleet tend reaper.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat

from .codex_retention import Refused, owned, process_paths, process_read, referenced


def sdk_arg0_link(path, entry, info):
    """Admit SDK dispatch links by metadata/text, never inspecting the binary."""
    if not stat.S_ISLNK(info.st_mode):
        return False
    parts = entry.relative_to(path).parts
    if (len(parts) != 4 or parts[:2] != ('tmp', 'arg0')
            or not parts[2].startswith('codex-arg0') or parts[2] == 'codex-arg0'
            or parts[3] not in ('apply_patch', 'applypatch', 'codex-linux-sandbox',
                                'codex-execve-wrapper')):
        return False
    # Path normalizes dot components, so reject them in the original link text.
    text = os.readlink(entry)
    if not text.startswith('/') or any(part in ('.', '..') for part in text.split('/')):
        return False
    target = Path(text)
    # Lead-spawned jobs can share the lead SDK; its dispatch leaves are equally
    # disposable. Keep the same exact layout and never inspect either target.
    for profile in ('worker', 'lead'):
        prefix = path.parent / profile / 'packages/standalone/releases'
        try:
            release = target.relative_to(prefix).parts
        except ValueError:
            continue
        if (len(release) == 3 and release[1:] == ('bin', 'codex')
                and text == str(prefix / release[0] / 'bin/codex')):
            return True
    return False


def snapshot(path):
    """Admit provisioned auth and SDK dispatch leaves without following them."""
    owned(path, directory=True)
    rows = []
    pending = [path]
    while pending:
        entry = pending.pop()
        info = owned(entry)
        # Provisioning shares operator auth by link; rmtree unlinks this
        # leaf, while the archive and byte census must never follow it.
        auth_link = entry == path / 'auth.json' and stat.S_ISLNK(info.st_mode)
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
                or auth_link or sdk_arg0_link(path, entry, info)):
            kind = ('symlink' if stat.S_ISLNK(info.st_mode) else
                    'socket' if stat.S_ISSOCK(info.st_mode) else
                    'fifo' if stat.S_ISFIFO(info.st_mode) else 'device-or-unknown')
            raise Refused(f'non-regular home entry: type={kind}')
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise Refused('hard-linked home entry')
        rows.append((str(entry.relative_to(path)), info.st_dev, info.st_ino,
                     info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        # os.walk classifies links by following them to discover directories.
        # Only lstat-proven directories enter this inventory traversal.
        if stat.S_ISDIR(info.st_mode):
            pending.extend(entry.iterdir())
    return sorted(set(rows))


def readers(proc=Path('/proc')):
    """An idle daemon may hold only CODEX_HOME, without an open session file."""
    paths = process_paths(proc)
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            cwd = process_read(process, 'cwd-readlink', lambda: os.readlink(process / 'cwd'))
            if cwd is not None:
                paths.add(cwd)
            environment = process_read(process, 'environ-read', lambda: (process / 'environ').read_bytes())
            for entry in (environment or b'').split(b'\0'):
                if entry.startswith(b'CODEX_HOME='):
                    paths.add(os.fsdecode(entry.split(b'=', 1)[1]))
        except FileNotFoundError:
            if process.exists():
                raise Refused('live holder inspection incomplete') from None
        except OSError as error:
            raise Refused(f'live holder inspection unavailable: operation=stat '
                          f'pid={int(process.name)} errno={error.errno}') from None
    return paths


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def physical(root, path, *, create=False):
    """Check each component; resolve() alone would bless a settings alias."""
    owned(root, directory=True)
    if root.resolve() != root:
        raise Refused('non-canonical store root')
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if create and not current.exists() and not current.is_symlink():
            current.mkdir(mode=0o700)
            sync_directory(current.parent)
        owned(current, directory=True)


def archive_sessions(root, name, path, rows):
    archive = root / 'history/codex' / name
    physical(root, archive, create=True)
    hashes = {}
    for rel, _, _, mode, *_ in rows:
        source = path / rel
        if source.suffix != '.jsonl' or not stat.S_ISREG(mode):
            continue
        expected = digest(source)
        target = archive / rel
        physical(root, target.parent, create=True)
        if target.exists() or target.is_symlink():
            info = owned(target)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or digest(target) != expected:
                raise Refused('session archive conflict')
        else:
            # Exclusive creation lets an interrupted copy fail closed on retry.
            with source.open('rb') as src, target.open('xb') as dst:
                os.chmod(target, 0o600)
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
        if digest(target) != expected or digest(source) != expected:
            raise Refused('session archive verification failed')
        with target.open('rb') as stream:
            os.fsync(stream.fileno())
        sync_directory(target.parent)
        hashes[rel] = expected
    manifest = archive / 'manifest.json'
    body = json.dumps({'schema': 'shantytown.codex-session-archive/v1',
                       'agent': name, 'sessions': hashes}, sort_keys=True) + '\n'
    if manifest.exists() or manifest.is_symlink():
        info = owned(manifest)
        if not stat.S_ISREG(info.st_mode) or manifest.read_text() != body:
            raise Refused('session manifest conflict')
    else:
        with manifest.open('x') as stream:
            os.chmod(manifest, 0o600)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
    with manifest.open('rb') as stream:
        os.fsync(stream.fileno())
    sync_directory(archive)
    return archive, hashes


def retire(root, name, *, dry_run=False, observe=None):
    """Caller holds the job ledger lock and proves DONE with no crew card."""
    root = Path(root).absolute()
    path = root / 'settings/codex' / ('agent-' + name)
    observe = readers if observe is None else observe
    try:
        from .ephemeral import is_ephemeral_name
        if not is_ephemeral_name(name):
            raise Refused('not an ephemeral name')
        detached = path.with_name('.retiring-' + path.name)
        if detached.exists() or detached.is_symlink():
            physical(root, detached)
            if path.exists() or path.is_symlink() or dry_run:
                raise Refused('interrupted retirement pending')
            # Deterministic quarantine names make a crash recoverable by tend.
            detached.rename(path)
        if not path.exists() and not path.is_symlink():
            return 'none'
        physical(root, path)
        if not shutil.rmtree.avoids_symlink_attacks:
            raise Refused('safe directory removal unavailable')
        before = snapshot(path)
        if referenced(path, observe()):
            raise Refused('live holder')
        if dry_run:
            return 'would retire'
        archive, hashes = archive_sessions(root, name, path, before)
        if snapshot(path) != before or referenced(path, observe()):
            raise Refused('home or live holder changed')
        path.rename(detached)
        try:
            active = observe()
            if referenced(path, active) or referenced(detached, active):
                raise Refused('live holder after detach')
            # Rename changes only the root directory's ctime. Recheck every
            # entry after the final holder scan so newly created sessions cannot
            # disappear merely because they were absent from the archive map.
            admitted = [row[:-1] if row[0] == '.' else row for row in before]
            current = [row[:-1] if row[0] == '.' else row for row in snapshot(detached)]
            if current != admitted:
                raise Refused('home inventory changed after detach')
            for rel, expected in hashes.items():
                if digest(detached / rel) != expected or digest(archive / rel) != expected:
                    raise Refused('session custody changed')
            shutil.rmtree(detached)
            sync_directory(path.parent)
        except BaseException:
            if detached.exists() and not path.exists():
                detached.rename(path)
            raise
        return 'retired'
    except (OSError, ValueError, Refused) as error:
        # Never include file contents or credential-bearing process data.
        reason = str(error) if isinstance(error, Refused) else type(error).__name__
        return f'kept (Codex home custody uncertain: {reason})'


def metrics(root):
    """All remaining eph homes, including unknown/live ones; no false zero on IO failure."""
    parent = Path(root).absolute() / 'settings/codex'
    count = allocated = 0
    try:
        settings = parent.parent
        if settings.exists() or settings.is_symlink():
            physical(Path(root).absolute(), settings)
        if parent.exists() or parent.is_symlink():
            physical(Path(root).absolute(), parent)
            for path in parent.iterdir():
                from .ephemeral import is_ephemeral_name
                name = path.name.removeprefix('.retiring-')
                if not name.startswith('agent-') or not is_ephemeral_name(name[6:]):
                    continue
                count += 1
                rows = snapshot(path)
                allocated += sum((path / row[0]).lstat().st_blocks * 512
                                 for row in rows if stat.S_ISREG(row[3]))
        return ('shantytown_ephemeral_codex_census_complete 1\n'
                f'shantytown_ephemeral_codex_unreaped_trees {count}\n'
                f'shantytown_ephemeral_codex_unreaped_bytes {allocated}\n')
    except (OSError, ValueError, Refused):
        return 'shantytown_ephemeral_codex_census_complete 0\n'
