"""Terminal job home custody, separate from opt-in role package retention.

# arming: library; terminal teardown and the existing fleet tend reaper.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat

from .codex_retention import (Refused, exited, owned, process_paths, process_read,
                              process_start, referenced)
import subprocess

# Boot time has whole-second resolution and birth time is read separately, so an
# unreadable process must have started this long before the home was created.
START_MARGIN = 2.0


class Readers(set):
    """Readable holder paths, plus the start time of each unreadable process."""

    def __init__(self, paths=(), started=None, denied=None, agents=()):
        super().__init__(paths)
        self.agents = set(agents)
        self.started = dict(started or {})
        self.denied = dict(denied or {})


def home_birth(path):
    """Filesystem birth time of `path`, or None when the kernel cannot say.

    Python exposes no statx birth time here; coreutils does. 0 or any failure
    means UNKNOWN, which keeps the home.
    """
    try:
        out = subprocess.run(['stat', '--format=%W', '--', str(path)], capture_output=True,
                             text=True, timeout=10, check=True).stdout.strip()
        birth = int(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return birth if birth > 0 else None


def held(path, observed):
    """A readable reference holds the home; so may an unreadable process.

    aegis-6av (sattler ruling D): a process whose files cannot be read, but which
    started before this home existed, did not inherit it and is not its job;
    it cannot hold it. One that started after the home's birth, or any process
    when birth time is unknown, keeps the home as custody-uncertain.
    """
    if referenced(path, observed):
        return True
    started = getattr(observed, 'started', {})
    if not started:
        return False
    birth = home_birth(path)
    late = sorted(pid for pid, start in started.items()
                  if birth is None or start >= birth - START_MARGIN)
    if late:
        operation, number = observed.denied.get(late[0], ('unknown', 0))
        why = 'home birth time unknown' if birth is None else 'started after home creation'
        raise Refused(f'live process inspection unavailable: operation={operation} '
                      f'pid={late[0]} errno={number} ({why})')
    return False


ARG0_LEAVES = {
    'arg0': ('apply_patch', 'applypatch', 'codex-linux-sandbox', 'codex-execve-wrapper'),
    'arg0-linux': ('apply_patch', 'applypatch', 'codex-linux-sandbox'),
}


def sdk_arg0_link(path, entry, info):
    """Admit SDK dispatch links by metadata/text, never inspecting the binary."""
    if not stat.S_ISLNK(info.st_mode):
        return False
    parts = entry.relative_to(path).parts
    if (len(parts) != 4 or parts[0] != 'tmp'
            or not parts[2].startswith('codex-arg0') or parts[2] == 'codex-arg0'):
        return False
    if parts[3] not in ARG0_LEAVES.get(parts[1], ()):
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
    """Admit provisioned auth, skill and SDK dispatch leaves without following them."""
    owned(path, directory=True)
    rows = []
    pending = [path]
    while pending:
        entry = pending.pop()
        info = owned(entry)
        parts = entry.relative_to(path).parts
        linux = parts[:2] == ('tmp', 'arg0-linux')
        if linux and len(parts) == 3 and not stat.S_ISDIR(info.st_mode):
            raise Refused('unexpected Linux SDK dispatch directory')
        if linux and len(parts) >= 4:
            # Generic home files would otherwise pass in place of dispatch
            # links. The existing home-wide holder scans cover the lock too.
            if entry.name == '.lock':
                if not stat.S_ISREG(info.st_mode) or info.st_size != 0:
                    raise Refused('invalid Linux SDK dispatch lock')
            elif not stat.S_ISLNK(info.st_mode):
                raise Refused('unexpected Linux SDK dispatch entry')
        # Provisioning shares operator auth by link; rmtree unlinks this
        # leaf, while the archive and byte census must never follow it.
        auth_link = entry == path / 'auth.json' and stat.S_ISLNK(info.st_mode)
        # The worktree may already be gone. Only inspect the link text.
        skill_link = False
        if (len(parts) == 2 and parts[0] == 'skills' and not entry.name.startswith('.')
                and stat.S_ISLNK(info.st_mode)):
            target = entry.readlink()
            skill_link = (target.is_absolute()
                          and target.parts[-3:] == ('.agents', 'skills', entry.name))
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
                or auth_link or skill_link or sdk_arg0_link(path, entry, info)):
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
            children = list(entry.iterdir())
            if linux and len(parts) == 3:
                expected = {*ARG0_LEAVES['arg0-linux'], '.lock'}
                if {child.name for child in children} != expected:
                    raise Refused('unexpected Linux SDK dispatch entry')
            pending.extend(children)
    return sorted(set(rows))


def readers(proc=Path('/proc')):
    """An idle daemon may hold only CODEX_HOME, without an open session file.

    Permission-denied processes are returned with their start times rather
    than refused; `held` judges them per home. A start time that cannot be read
    refuses here, exactly as the denial did before.
    """
    denied = {}
    agents = set()
    paths = process_paths(proc, unreadable=denied)
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            cwd = process_read(process, 'cwd-readlink', lambda: os.readlink(process / 'cwd'),
                               denied)
            if cwd is not None:
                paths.add(cwd)
            environment = process_read(process, 'environ-read',
                                       lambda: (process / 'environ').read_bytes(), denied)
            for entry in (environment or b'').split(b'\0'):
                if entry.startswith(b'SHANTY_AGENT='):
                    agents.add(os.fsdecode(entry.split(b'=', 1)[1]))
                if entry.startswith(b'CODEX_HOME='):
                    paths.add(os.fsdecode(entry.split(b'=', 1)[1]))
        except FileNotFoundError:
            if process.exists() and not exited(process):
                raise Refused('live holder inspection incomplete') from None
        except OSError as error:
            raise Refused(f'live holder inspection unavailable: operation=stat '
                          f'pid={int(process.name)} errno={error.errno}') from None
    started = {}
    for pid, (operation, number) in denied.items():
        try:
            started[pid] = process_start(proc / str(pid))
        except FileNotFoundError:
            if (proc / str(pid)).exists():
                raise Refused(f'live process inspection unavailable: operation={operation} '
                              f'pid={pid} errno={number}') from None
        except (OSError, ValueError, IndexError, StopIteration):
            raise Refused(f'live process inspection unavailable: operation={operation} '
                          f'pid={pid} errno={number}') from None
    return Readers(paths, started, denied, agents)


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
        if held(path, observe()):
            raise Refused('live holder')
        if dry_run:
            return 'would retire'
        archive, hashes = archive_sessions(root, name, path, before)
        if snapshot(path) != before or held(path, observe()):
            raise Refused('home or live holder changed')
        path.rename(detached)
        try:
            active = observe()
            if referenced(path, active) or held(detached, active):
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


def _metadata(parent, name):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if info.st_uid != os.getuid():
        raise Refused('unowned census entry')
    return info


def _entries(directory):
    with os.scandir(directory) as found:
        return {(entry.name, entry.inode()) for entry in found}


@contextmanager
def _directory(parent, name, info, *, frozen=False):
    # Pin every descent. A directory replaced after inspection must never
    # redirect the scan, even if the replacement is another owned directory.
    # Only `frozen` also refuses changed entries: a live job writes in its home
    # all the time, and comparing ctime everywhere made most censuses fail.
    if not stat.S_ISDIR(info.st_mode):
        raise Refused('expected census directory')
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
    try:
        if not os.path.samestat(info, os.fstat(fd)):
            raise Refused('directory replaced before census')
        entries = _entries(fd) if frozen else None
        yield fd
        after = _metadata(parent, name)
        if not os.path.samestat(info, after):
            raise Refused('directory replaced during census')
        # Many kernels stamp ctime from a clock that ticks every few milliseconds,
        # so two changes in one tick look like none. Compare the entries as well.
        if frozen and (info.st_ctime_ns != after.st_ctime_ns or entries != _entries(fd)):
            raise Refused('directory changed during census')
    finally:
        os.close(fd)


def _allocated(directory):
    """Point-in-time bytes: a live job may add, grow or remove entries meanwhile."""
    total = 0
    for name in os.listdir(directory):
        try:
            info = _metadata(directory, name)
            if stat.S_ISDIR(info.st_mode):
                with _directory(directory, name, info) as child:
                    total += _allocated(child)
        except FileNotFoundError:
            # Gone since the listing. Every other failure stays a refusal, and
            # a vanished home is refused by the caller, never skipped here.
            continue
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                raise Refused('hard-linked home entry')
            total += info.st_blocks * 512
        # Links and special files have no regular-file bytes. Only retirement
        # needs to decide whether it is safe to dispose of them.
    return total


def _census(root):
    from .ephemeral import is_ephemeral_name

    root_info = owned(root, directory=True)
    if root.resolve(strict=True) != root:
        raise Refused('non-canonical store root')
    count = allocated = 0
    with ExitStack() as stack:
        parent = stack.enter_context(_directory(None, root, root_info))
        for component in ('settings', 'codex'):
            try:
                info = _metadata(parent, component)
            except FileNotFoundError:
                # Only a missing optional component means an empty store.
                return 0, 0
            # The set of homes must hold still. A home retired, detached or
            # restored mid-scan could be missed, or counted with partial bytes.
            parent = stack.enter_context(
                _directory(parent, component, info, frozen=component == 'codex'))
        for entry in os.listdir(parent):
            name = entry.removeprefix('.retiring-')
            if not name.startswith('agent-') or not is_ephemeral_name(name[6:]):
                continue
            with _directory(parent, entry, _metadata(parent, entry)) as home:
                allocated += _allocated(home)
                count += 1
    return count, allocated


def metrics(root):
    """All remaining eph homes, including unknown/live ones; no false zero on IO failure."""
    try:
        count, allocated = _census(Path(root).absolute())
        return ('shantytown_ephemeral_codex_census_complete 1\n'
                f'shantytown_ephemeral_codex_unreaped_trees {count}\n'
                f'shantytown_ephemeral_codex_unreaped_bytes {allocated}\n')
    except (OSError, ValueError, Refused, RecursionError):
        return 'shantytown_ephemeral_codex_census_complete 0\n'
