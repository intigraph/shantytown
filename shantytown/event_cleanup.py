"""Event-bound reclamation of declared, regenerable storage.

No global sweep. Unknown Git state or process ownership retains storage. A primary
checkout is never removed. External targets require an explicit owner/repo row.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

DERIVED = {'target', 'node_modules', '.venv', '__pycache__', 'dist', 'build', '.pytest_cache'}


def derived(path):
    """Build output or cache by name; an mdbook `book` dir only beside its
    `book.toml` (a bare `book` name is too broad: dearing, aegis-wye3)."""
    path = Path(path)
    if path.name in DERIVED:
        return True
    toml = path.parent / 'book.toml'
    return path.name == 'book' and toml.is_file() and not toml.is_symlink()
# Triggers that mark a job's end: its tree is never resumed in place, so build
# output is reaped whatever the verdict. `pressure` replays it below the disk
# floor; `sweep` replays it once a retained tree's diagnosis window closes.
ENDED = ('ephemeral', 'pressure', 'sweep')
TRIGGERS = ('cycle', 'ephemeral', 'pressure', 'sweep')


# How long a cleanup waits on another holder of `cleanup/lock` before it
# refuses. 2026-12-11 a spawn sat silently behind a reap that held the lock
# across every fetch, push and status of dozens of ended trees.
LOCK_WAIT_S = 30.0
# A hold at least this long is appended to `cleanup/holds.jsonl` (pid, command,
# seconds), so waiters' complaints can be matched to what held the lock.
HOLD_REPORT_S = 1.0


class LockBusy(TimeoutError):
    """Another process held the cleanup lock past the bound."""


def _holder(path):
    try:
        return path.read_text().strip() or 'unknown'
    except OSError:
        return 'unknown'


@contextmanager
def held(state, *, wait=None):
    """The cleanup lock, for local file work only: never across git or gh.

    A waiter names the holder's pid and refuses after `wait` seconds instead of
    hanging silently; the holder writes its pid while it holds the lock."""
    wait = LOCK_WAIT_S if wait is None else wait
    path = Path(state) / 'lock'
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = _holder(path)
            print(f'cleanup: waiting on {path} held by pid {holder} '
                  f'(refusing after {wait:g}s)', file=sys.stderr)
            deadline = time.monotonic() + wait
            while True:
                time.sleep(0.05)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockBusy(f'cleanup lock {path} held by pid {_holder(path)}; '
                                       f'refused after {wait:g}s') from None
        start = time.monotonic()
        try:
            os.ftruncate(lock.fileno(), 0)
            lock.write(str(os.getpid()))
            lock.flush()
            yield
        finally:
            seconds = time.monotonic() - start
            if seconds >= HOLD_REPORT_S:
                try:
                    with (Path(state) / 'holds.jsonl').open('a') as log:
                        log.write(json.dumps(dict(at=time.time(), pid=os.getpid(),
                                                  command=' '.join(sys.argv[:4])[:200],
                                                  seconds=round(seconds, 3))) + '\n')
                except OSError:
                    pass  # the record is diagnostic; the release must not fail
            os.ftruncate(lock.fileno(), 0)
            fcntl.flock(lock, fcntl.LOCK_UN)


def git(*args):
    # A preview must not write: plain `git status` refreshes the index file.
    return subprocess.run(['git', '--no-optional-locks', *map(str, args)],
                          capture_output=True, text=True, timeout=30)


def inside(path, root):
    return path == root or root in path.parents


def real_directory(path):
    path = Path(path).absolute()
    return '..' not in path.parts and path.is_dir() and all(not p.is_symlink() for p in (path, *path.parents))


def directory_identity(path):
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and real_directory(path):
            return info.st_dev, info.st_ino
    except OSError as error:
        raise ValueError('directory identity unreadable') from error
    raise ValueError('directory changed')


def projected_skill_links(tree):
    """The skill links st's tooling projection made in `tree`, proven by its
    receipt: every recorded link points at its recorded target outside the
    tree. Each ended job tree carries them, and refusing them as foreign links
    kept every clean ended tree (2026-12-16: ~475 trees, 0 bytes freed while
    the fleet disk fell below the build guard). Unproven receipts prove none."""
    from .ephemeral_worktrees import _tooling_receipt_proven
    from .tooling import RECEIPT
    tree = Path(tree)
    if not _tooling_receipt_proven(tree):
        return frozenset()
    names = json.loads((tree / RECEIPT).read_text())['skills']
    return frozenset(tree / harness / 'skills' / name for name in names
                     for harness in ('.claude', '.agents')
                     if (tree / harness / 'skills' / name).is_symlink())


# Sizing reads every file's inode, which on a busy disk costs as much as the
# deletion. After this long a folder's size is a lower bound: the walk goes on
# with the directories alone, because the refusals below need those.
SIZE_S = 10.0
#: Until when this process may look through ended jobs' trees; None: no limit.
_WALK_UNTIL: ContextVar[float | None] = ContextVar('cleanup_walk_until', default=None)


@contextmanager
def bounded(seconds):
    """One time limit for all the trees that are looked through inside."""
    token = _WALK_UNTIL.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _WALK_UNTIL.reset(token)


def out_of_time():
    until = _WALK_UNTIL.get()
    return until is not None and time.monotonic() >= until


def allocated(path, links=frozenset(), *, uv_cache=False):
    """Allocated bytes, matching du; never follow links or cross mounts.

    `links` are proven projected kit links: counted as links, not followed.
    A verified uv cache also contains wheel links to archive directories.
    Elsewhere any other directory link or mount point refuses."""
    device = path.stat().st_dev
    seen = set()
    total = 0
    sized_until = time.monotonic() + SIZE_S
    def unreadable(error):
        raise error
    for folder, dirs, files in os.walk(path, followlinks=False, onerror=unreadable):
        if out_of_time():
            raise ValueError('time for this pass used up; a later pass looks again')
        for p in [Path(folder), *(Path(folder) / f for f in files)]:
            if time.monotonic() >= sized_until and p != Path(folder):
                break
            st = p.lstat()
            if st.st_dev != device:
                raise ValueError('nested filesystem')
            key = (st.st_dev, st.st_ino)
            if key not in seen:
                total += st.st_blocks * 512
                seen.add(key)
        for d in dirs:
            p = Path(folder) / d
            if (uv_cache or p in links) and p.is_symlink():
                st = p.lstat()
                if (st.st_dev, st.st_ino) not in seen:
                    total += st.st_blocks * 512
                    seen.add((st.st_dev, st.st_ino))
                continue
            if p.is_symlink() or p.stat().st_dev != device:
                raise ValueError('nested link or filesystem')
    return total


def user_manager_pid():
    """The system manager's identity for our user supervisor, or UNKNOWN."""
    try:
        result = subprocess.run(
            ['systemctl', 'show', f'user@{os.getuid()}.service', '--property=MainPID', '--value'],
            capture_output=True, text=True, timeout=5)
        value = result.stdout.strip()
        return int(value) if result.returncode == 0 and value.isascii() and value.isdecimal() and int(value) > 1 else None
    except (OSError, subprocess.SubprocessError):
        return None


def is_user_manager(process, manager):
    """Only the exact systemd user supervisor cannot hold job worktree state.

    Its uid is checked by the caller before this exemption. Any incomplete or
    changed identity goes through the ordinary private-state check instead.
    """
    if manager is None or process.name != str(manager):
        return False
    try:
        parents = [line.split() for line in (process / 'status').read_text().splitlines()
                   if line.startswith('PPid:')]
        return (process / 'comm').read_text().strip() == 'systemd' and parents == [['PPid:', '1']]
    except OSError:
        return False


def quiescent_process(process, manager):
    """Zombies have no open files; sd-pam must be the verified user manager's child."""
    try:
        status = dict(line.split(':', 1) for line in (process / 'status').read_text().splitlines() if ':' in line)
        state = status.get('State', '').split()
        if state and state[0] == 'Z':
            return True
        if manager is None or status.get('PPid', '').strip() != str(manager):
            return False
        parent = process.parent / str(manager)
        return ((process / 'comm').read_text().strip() in {'sd-pam', '(sd-pam)'}
                and parent.stat().st_uid == os.getuid() and is_user_manager(parent, manager))
    except OSError:
        return False


def process_exe(process):
    try:
        exe = Path(os.readlink(process / 'exe').removesuffix(' (deleted)'))
        return exe if exe.is_absolute() else None
    except OSError:
        return None


def noncrew_identity(exe):
    return exe is not None and (exe == Path('/usr/bin/ssh-agent') or
                               inside(exe, Path.home() / '.local/share/Steam'))


def unreadable_blocks(process):
    """The fourth-class fallback uses executable identity, never a display name.

    An unidentifiable owned PID does not establish crew activity. Known cwd/fd
    use is checked first; unreadable ownership still blocks in the caller.
    Versioned Python interpreters execute crew scripts too.
    """
    return crew_tool(process_exe(process))


def crew_tool(exe):
    """An executable that identifies crew work; shared with the macOS probe."""
    if exe is None:
        return False
    name = exe.name
    python = name == 'python' or (name.startswith('python') and name[6:].replace('.', '').isdecimal())
    return python or name in {'git', 'codex', 'claude', 'node', 'cargo', 'rustc', 'sd', 'st'}


def process_links(process):
    # Inspect a known cwd before an unreadable fd directory can invoke the fallback.
    yield process / 'cwd'
    yield from (process / 'fd').iterdir()


def in_use(path, proc=Path('/proc')):
    """Check owned processes; unreadable state blocks only identified crew tools."""
    if not proc.is_dir():
        # macOS has no procfs, so every ended job's worktree read as unknown
        # and none was ever removed there. Ask the kernel through libproc.
        if proc == Path('/proc') and sys.platform == 'darwin':
            from .macos_processes import in_use as macos_in_use
            return macos_in_use(path)
        return None
    unknown = False
    manager = user_manager_pid()
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        owned = False
        try:
            # Crew/job processes share the executor's uid. Foreign processes
            # may be hidden by procfs and do not establish use of our trees.
            if process.stat().st_uid != os.getuid():
                continue
            owned = True
            if is_user_manager(process, manager) or quiescent_process(process, manager):
                continue
            if noncrew_identity(process_exe(process)):
                continue
            unreadable = False
            for link in process_links(process):
                try:
                    target = Path(os.readlink(link).removesuffix(' (deleted)'))
                except FileNotFoundError:
                    continue
                except OSError:
                    unreadable = True
                    continue
                if target.is_absolute() and inside(target, path):
                    return True
            if unreadable and unreadable_blocks(process):
                unknown = True
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            if not owned or unreadable_blocks(process):
                unknown = True
    return None if unknown else False


def ignored_directories(tree, run=git):
    result = run('-C', tree, 'ls-files', '-z', '--others', '--ignored', '--exclude-standard', '--directory')
    if result.returncode:
        raise ValueError('ignored inventory unreadable')
    for rel in result.stdout.split('\0'):
        p = tree / rel.rstrip('/')
        if not rel or not derived(p) or not real_directory(p) or not inside(p, tree) or p == tree:
            continue
        identity = directory_identity(p)
        tracked = run('-C', tree, 'ls-files', '-z', '--', str(p.relative_to(tree)))
        if tracked.returncode or tracked.stdout:
            continue
        yield p, identity


# What job_validation puts in `.work/validation-*`: clones of a committed head
# and their receipts.
VALIDATION_PARTS = {'source', 'base', 'candidate-receipts', 'base-receipts'}


def validation_copies(tree, run=git):
    """Copies that a validation killed midway left behind, build output included.

    The validation removes its own copy when it ends. Git lists an ignored
    `.work/` as one entry, so `ignored_directories` never names them. A folder
    that holds anything else, or a tracked file, is not one of ours."""
    parent = tree / '.work'
    if not real_directory(parent):
        return
    for p in sorted(parent.glob('validation-*')):
        if not real_directory(p):
            continue
        identity = directory_identity(p)
        if not {e.name for e in p.iterdir()} <= VALIDATION_PARTS:
            continue
        tracked = run('-C', tree, 'ls-files', '-z', '--', str(p.relative_to(tree)))
        if tracked.returncode or tracked.stdout:
            continue
        yield p, identity


CACHEDIR_SIGNATURE = b'Signature: 8a477f597d28d172789f06886806bc55'


def job_tool_caches(tree, owner, rec, run):
    """A fresh job path and a cache tag prove more than a directory name.

    Git can collapse the ignored .work tree to one entry even when an
    individual file below it has since been added to the index.
    """
    from .ephemeral import JOB_TOOL_ENV
    path = tree / '.work' / 'job-env' / JOB_TOOL_ENV['UV_CACHE_DIR']
    if (not rec or rec.get('name') != owner or rec.get('workspace') != str(tree)
            or rec.get('job_uv_cache') != str(path) or not real_directory(path)):
        return
    identity = directory_identity(path)
    tag = path / 'CACHEDIR.TAG'
    try:
        if tag.is_symlink() or not tag.is_file():
            return
        with tag.open('rb') as stream:
            if stream.read(len(CACHEDIR_SIGNATURE)) != CACHEDIR_SIGNATURE:
                return
        tracked = run('-C', tree, 'ls-files', '-z', '--', str(path.relative_to(tree)))
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError('job cache inventory unreadable') from error
    if tracked.returncode or tracked.stdout != '':
        raise ValueError('job cache tracked or inventory unreadable')
    if directory_identity(path) != identity:
        raise ValueError('job cache directory changed during inventory')
    yield path, identity


# Beside held work only output whose name or mark proves it is a cache: `build`
# and `dist` may hold something a job meant to keep, and an ignored `target/`
# without cargo's mark is someone's output, not debris (#765).
HELD_REBUILDABLE = {'target', 'node_modules', '.venv', '__pycache__'}


def held_rebuildable(path):
    if path.name not in HELD_REBUILDABLE:
        return False
    if path.name != 'target':
        return True
    tag = path / 'CACHEDIR.TAG'
    return (tag.is_file() and not tag.is_symlink()) or (path.parent / 'Cargo.toml').is_file()


# Linked worktrees share remote refs. Cache failures too so an unavailable
# remote refuses cleanup for every linked tree without repeated fetches.
_fetched: dict | None = None


@contextmanager
def one_fetch_per_repository():
    global _fetched
    outer = _fetched
    if outer is None:
        _fetched = {}
    try:
        yield
    finally:
        if outer is None:
            _fetched = None


def fetch_repository(tree, run=git):
    """`git fetch --prune --all` for the repository `tree` belongs to.

    --prune on every remote: a branch deleted upstream must not keep looking
    like a remote copy of the tree's commits."""
    memo = _fetched
    if memo is None:
        return run('-C', tree, 'fetch', '--prune', '--all')
    common = run('-C', tree, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    key = common.stdout.strip() if not common.returncode else ''
    if not key:
        return run('-C', tree, 'fetch', '--prune', '--all')
    if key not in memo:
        memo[key] = run('-C', tree, 'fetch', '--prune', '--all')
    return memo[key]


def projected_instructions(tree, record):
    """Markers alone cannot distinguish provisioning from edits inside the block."""
    from .ephemeral import INSTRUCTION_FILES
    from .kit_projection import RECEIPT, fingerprint, read
    from .tooling import is_committed_plus_block

    name = record[3:]
    if record[:3] != '?? ' or name not in (*INSTRUCTION_FILES, RECEIPT):
        return False
    try:
        files = read(tree)

        def unchanged(key):
            path = Path(tree) / key
            return (key in INSTRUCTION_FILES and key in files
                    and fingerprint(tree, key) == files[key] and not path.is_symlink()
                    and is_committed_plus_block('', path.read_bytes().decode()) is not None)

        if name == RECEIPT:
            return all(unchanged(key) for key in files)
        return unchanged(name)
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def remote_contains(tree, run, peer, head):
    """A narrow refspec can leave deleted branches behind even after fetch --prune."""
    prefix = f'refs/remotes/{peer}/'
    local = run('-C', tree, 'for-each-ref', '--contains=' + head,
                '--format=%(objectname) %(refname)', prefix)
    if local.returncode or not local.stdout.strip():
        return False
    advertised = run('-C', tree, 'ls-remote', '--heads', peer)
    if advertised.returncode:
        return False
    tips = set(advertised.stdout.splitlines())
    for line in local.stdout.splitlines():
        oid, _, ref = line.partition(' ')
        if ref.startswith(prefix) and f'{oid}\trefs/heads/{ref[len(prefix):]}' in tips:
            return True
    return False


def tree_refusal(tree, run=git, *, fetch=True):
    listing = run('-C', tree, 'worktree', 'list', '--porcelain')
    if listing.returncode:
        return 'worktree inventory unreadable'
    entries = listing.stdout.split('\n\n')
    entry = next((e for e in entries if e.splitlines() and e.splitlines()[0] == f'worktree {tree}'), None)
    if entry is None or '\nlocked' in entry:
        return 'unregistered or locked worktree'
    # The repository's stash list is shared by every linked worktree; only a
    # stash naming this tree's branch is its work (aegis-wye3).
    from .fleet_storage import own_stash
    if own_stash(Path(tree), run):
        return 'stash present or unreadable'
    # No --ignored: ignored files never refused a tree, and listing them one by
    # one walked every .venv, ~2s per ended tree, twice per removal.
    state = run('-C', tree, 'status', '--porcelain', '-z', '--untracked-files=all')
    if state.returncode or any(not projected_instructions(tree, record)
                               for record in state.stdout.split('\0') if record):
        return 'dirty or untracked work, or unreadable status'
    # A project can exclude either instruction file. Restrict the ignored
    # scan to these two paths so it never walks dependency or build trees.
    from .ephemeral import INSTRUCTION_FILES
    ignored = run('-C', tree, 'ls-files', '--others', '--ignored', '--exclude-standard',
                  '-z', '--', *INSTRUCTION_FILES)
    if ignored.returncode or any(not projected_instructions(tree, '?? ' + name)
                                 for name in ignored.stdout.split('\0') if name):
        return 'ignored instructions unverified'
    peers = run('-C', tree, 'remote')
    if peers.returncode or not peers.stdout.strip():
        return 'no configured remote'
    if fetch:
        fetched = fetch_repository(tree, run)
        if fetched.returncode:
            return 'remote refresh failed'
    if not any(remote_contains(tree, run, peer, 'HEAD') for peer in peers.stdout.splitlines()):
        return 'HEAD not backed by a fetched remote'
    return ''


def policy(root, owner):
    path = Path(root) / 'cleanup.json'
    if not path.exists():
        return {'targets': [], 'keep': []}
    if path.is_symlink():
        raise ValueError('cleanup policy symlink')
    data = json.loads(path.read_text())
    if data.get('version') != 1:
        raise ValueError('unknown cleanup policy version')
    row = data.get('owners', {}).get(owner, {})
    targets, keep = row.get('targets', []), row.get('keep', [])
    if not isinstance(targets, list) or not isinstance(keep, list):
        raise ValueError('invalid owner cleanup declaration')
    for t in targets:
        if set(t) != {'path', 'repo'} or not all(isinstance(v, str) and Path(v).is_absolute() for v in t.values()):
            raise ValueError('external target needs exact absolute path and repo')
    if any(not isinstance(k, str) or not Path(k).is_absolute() for k in keep):
        raise ValueError('keep paths must be absolute')
    return {'targets': targets, 'keep': keep}


def _worktree_counts(root):
    # Counting live trees also probes workspace mounts. Only the sweep can do
    # that safely, and an expired snapshot cannot establish a healthy zero.
    try:
        snapshot = json.loads((Path(root) / 'cleanup/worktree-counts.json').read_text())
        if time.time() - snapshot['checked'] <= 900 and isinstance(snapshot['body'], str):
            return snapshot['body']
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return '# eph worktree counts UNKNOWN\n'


def metrics(root):
    from .workspace_preservation import metrics as preservation_metrics
    path = Path(root) / 'cleanup' / 'bytes.json'
    try:
        totals = json.loads(path.read_text()) if path.exists() else {}
        totals = {t: int(totals.get(t, 0)) for t in TRIGGERS}
        if any(v < 0 for v in totals.values()):
            raise ValueError('negative total')
    except (OSError, ValueError, TypeError, AttributeError):
        return (preservation_metrics(root) + _worktree_counts(root)
                + '# cleanup counter unavailable; totals unknown\n')
    return preservation_metrics(root) + _worktree_counts(root) + '# TYPE st_cleanup_bytes_freed_total counter\n' + ''.join(
        f'st_cleanup_bytes_freed_total{{trigger="{t}"}} {int(totals.get(t, 0))}\n'
        for t in TRIGGERS)


class ProtectedPathUnknown(ValueError):
    """A receipt or log path whose real location cannot be established."""


def _protected(root):
    # A `logs -> logs` loop made Path.resolve() raise RuntimeError on 3.11
    # and 3.12, which escaped every handler and interrupted a lifecycle
    # cycle; 3.13+ returns the looping link unresolved instead. Either way
    # what the path protects is unknown, so nothing may be reaped.
    paths = []
    for name in ('cleanup', 'logs', 'log'):
        try:
            path = (Path(root) / name).resolve()
        except RuntimeError as error:
            raise ProtectedPathUnknown(f'{name} path unresolvable: {error}') from error
        if path.is_symlink():
            raise ProtectedPathUnknown(f'{name} path unresolvable: symlink loop at {path}')
        paths.append(path)
    return paths


def cleanup(root, owner, trees, *, primary=(), trigger, run=git, busy=None, log=print, rec=None,
            retain_until=None, dry_run=True):
    """Only caller-declared own trees, plus exact configured owner targets.

    Preview by default: no fetch, rescue push, removal, receipt or counter.
    Lifecycle callers pass dry_run=False to remove.
    Returns per-path dispositions. Refusals do not interrupt a cycle/teardown.
    Caller must prove the lifecycle boundary; no periodic caller is installed.
    """
    if not dry_run:
        from . import job_caller
        trees = tuple(trees)
        if why := job_caller.refusal(root, 'clean up worktrees', owner=owner, trees=trees):
            log(f'cleanup {trigger}: refused: {why}')
            return [dict(path=str(root), bytes=0, reason='cleanup refused: ' + why)]
    from . import discard
    busy = in_use if busy is None else busy
    rows = []
    state = Path(root) / 'cleanup'
    def locked():
        return nullcontext() if dry_run else held(state)

    if not dry_run:
        state.mkdir(parents=True, exist_ok=True)
    # The lock covers the snapshot, each delete with its re-check, and the
    # receipts. Inspection (fetch, rescue push, status) runs outside it: held
    # across that I/O it queued every spawn behind one slow remote.
    try:
        # Receipts and logs can sit inside ignored build output (a `build/` state
        # root); reaping them would erase the record of what was reaped.
        protected = _protected(root)
        with locked():
            cfg = policy(root, owner)
        trees = list(dict.fromkeys(Path(p).absolute() for p in trees if p))
        primary = {Path(p).absolute() for p in primary if p}
        keep = {Path(p).absolute() for p in cfg['keep']}
        # External targets are never inferred from basename, age or a global
        # cargo directory. Keep the newest declared target per repository.
        groups = {}
        registered = set()
        for target in cfg['targets']:
            p = Path(target['path'])
            if real_directory(p):
                common = run('-C', target['repo'], 'rev-parse', '--path-format=absolute', '--git-common-dir')
                if common.returncode == 0 and common.stdout.strip():
                    groups.setdefault(common.stdout.strip(), []).append(p)
                    registered.add(p)
        from .workspace_preservation import guard as preserve, inspect, retire

        def guard(root, owner, tree, **kwargs):
            # The preservation guard records receipts and may push a rescue
            # branch; a preview only observes.
            if not dry_run:
                return preserve(root, owner, tree, **kwargs)
            try:
                observed = inspect(tree, kwargs['run'])
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                return 'workspace retained: Git state UNKNOWN: ' + str(error)
            reason = ', '.join(key for key, present in observed.items() if present)
            return 'workspace retained: ' + reason if reason else ''

        blocked = set()
        candidates = {}
        for tree in trees:
            if real_directory(tree):
                listing = run('-C', tree, 'worktree', 'list', '--porcelain')
                entry = next((e for e in listing.stdout.split('\n\n')
                              if e.splitlines() and e.splitlines()[0] == f'worktree {tree}'), '')
                if listing.returncode or not entry or '\nlocked' in entry:
                    rows.append(dict(path=str(tree), bytes=0, reason='unregistered or locked worktree'))
                    continue
                # Inside a failed job's diagnosis window nothing is released
                # (D3 would archive and drop its untracked evidence early).
                released = trigger in ENDED and (retain_until is None
                                                 or time.time() >= retain_until)
                refusal = guard(root, owner, tree, run=run, rec=rec, release=released)
                if not refusal and retain_until is not None and time.time() < retain_until:
                    # A failed or blocked job's tree stays for diagnosis;
                    # its caches do not, and the hold is not a refusal.
                    refusal = 'retained for diagnosis until ' + time.strftime(
                        '%Y-%m-%dT%H:%MZ', time.gmtime(retain_until))
                if refusal:
                    blocked.add(tree)
                    rows.append(dict(path=str(tree), bytes=0, reason=refusal))
                    # 2026-12-11 ended jobs whose trees were held for work
                    # kept their cargo targets (one 54G) until the disk
                    # floor queued every spawn. Held work is the commits
                    # and edits; ignored, untracked build output beside it
                    # is always rebuildable, so a job-end reaps it anyway.
                    if trigger not in ENDED:
                        continue
                try:
                    found = {p: ('ignored build output', identity)
                             for p, identity in ignored_directories(tree, run)
                             if tree not in blocked or held_rebuildable(p)}
                    if trigger in ENDED:
                        for p, identity in validation_copies(tree, run):
                            found[p] = ('validation copy', identity)
                        for p, identity in job_tool_caches(tree, owner, rec, run):
                            found[p] = ('job tool cache', identity)
                    candidates.update(found)
                except ValueError as error:
                    # Whole-tree removal must not bypass an unknown inventory.
                    blocked.add(tree)
                    rows.append(dict(path=str(tree), bytes=0, reason=str(error)))
        for target in cfg['targets']:
            p, repo = Path(target['path']), Path(target['repo'])
            if (p in registered and real_directory(p) and real_directory(repo) and p != repo
                    and not inside(repo, p)):
                identity = directory_identity(p)
                tag = p / 'CACHEDIR.TAG'
                if not tag.is_file() or tag.is_symlink():
                    continue
                refusal = guard(root, owner, repo, run=run, rec=rec)
                if refusal:
                    rows.append(dict(path=str(p), bytes=0, reason=refusal))
                    continue
                candidates.setdefault(p, ('declared cargo target', identity))
        # In-tree Cargo targets participate in the same per-repository
        # warm policy as external targets; other derived output is disposable.
        # An ended job's tree is never resumed in place, so keeping its own
        # target "warm" only kept the tree and its gigabytes alive.
        for tree in (() if trigger in ENDED else trees):
            if not real_directory(tree):
                continue
            common = run('-C', tree, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            if common.returncode:
                continue
            for path in candidates:
                if path.name == 'target' and inside(path, tree):
                    groups.setdefault(common.stdout.strip(), []).append(path)
        for targets in groups.values():
            keep.add(max(targets, key=lambda p: p.stat().st_mtime_ns))
        for path, (reason, identity) in candidates.items():
            job_cache = reason == 'job tool cache'
            repository = next((t for t in trees if inside(path, t)), None)
            if repository is None:
                repository = next(Path(t['repo']) for t in cfg['targets'] if Path(t['path']) == path)
            refusal = ('' if repository in blocked
                       else guard(root, owner, repository, run=run, rec=rec, attempt_rescue=False))
            if refusal:
                rows.append(dict(path=str(path), bytes=0, reason=refusal))
                continue
            if any(inside(p, path) or inside(path, p) for p in protected):
                rows.append(dict(path=str(path), bytes=0, reason='cleanup receipts or logs retained'))
                continue
            if any(inside(path, k) or inside(k, path) for k in keep):
                rows.append(dict(path=str(path), bytes=0, reason='kept warm'))
                continue
            use = busy(path)
            if use is not False:
                rows.append(dict(path=str(path), bytes=0, reason='in use' if use else 'process state unknown'))
                continue
            try:
                size = allocated(path, uv_cache=job_cache)
            except (OSError, ValueError) as error:
                # A refused nested link/mount must not stop independent paths.
                rows.append(dict(path=str(path), bytes=0,
                                 reason=f'allocation refused: {type(error).__name__}: {error}'))
                continue
            if dry_run:
                rows.append(dict(path=str(path), bytes=0, planned_bytes=size,
                                 reason='would remove ' + reason))
                continue
            # A second observation immediately before removal, under the
            # lock; uncertain process reads never count as an idle target.
            with held(state):
                try:
                    if busy(path) is not False:
                        raise ValueError('use changed or unknown')
                    if job_cache:
                        fresh = list(job_tool_caches(repository, owner, rec, run))
                        if fresh != [(path, identity)]:
                            raise ValueError('job cache ownership or directory changed')
                    if directory_identity(path) != identity:
                        raise ValueError('directory changed')
                except ValueError as error:
                    # Removing the whole tree later would undo this refusal.
                    blocked.add(repository)
                    rows.append(dict(path=str(path), bytes=0, reason=str(error)))
                    continue
                if trigger in ENDED:
                    # Beside the tree, not in it: a hidden folder inside would
                    # read as untracked work and keep the tree.
                    try:
                        discard.aside(root, path, owner=owner, identity=identity,
                                      beside=repository.parent if inside(path, repository) else None)
                    except (OSError, ValueError) as error:
                        blocked.add(repository)
                        rows.append(dict(path=str(path), bytes=0, reason=f'removal refused: {error}'))
                        continue
                else:
                    shutil.rmtree(path)
            rows.append(dict(path=str(path), bytes=size, reason=reason))
        for tree in trees:
            if not real_directory(tree):
                continue
            if tree in blocked:
                continue
            if any(inside(p, tree) or inside(tree, p) for p in protected):
                rows.append(dict(path=str(tree), bytes=0, reason='cleanup receipts or logs retained'))
                continue
            if tree in primary or not (tree / '.git').is_file():
                rows.append(dict(path=str(tree), bytes=0, reason='primary checkout retained'))
                continue
            refusal = ('contains kept warm target' if any(inside(k, tree) for k in keep)
                       else tree_refusal(tree, run, fetch=not dry_run))
            # Say which: one joint reason hid that the holder was the
            # job's own teardown, not a process state read that failed.
            if not refusal and (use := busy(tree)) is not False:
                refusal = 'worktree in use' if use else 'worktree process state unknown'
            if refusal:
                rows.append(dict(path=str(tree), bytes=0, reason=refusal))
                continue
            try:
                size = allocated(tree, projected_skill_links(tree))
            except (OSError, ValueError) as error:
                rows.append(dict(path=str(tree), bytes=0,
                                 reason=f'allocation refused: {type(error).__name__}: {error}'))
                continue
            # --force is needed for ignored files only. No branch deletion;
            # clean status, stash and remote proof above precede it.
            common = run('-C', tree, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            if common.returncode or not common.stdout.strip():
                rows.append(dict(path=str(tree), bytes=0, reason='common repository unknown'))
                continue
            refusal = (guard(root, owner, tree, run=run, rec=rec, attempt_rescue=False)
                       or tree_refusal(tree, run, fetch=False))
            if refusal or busy(tree) is not False:
                rows.append(dict(path=str(tree), bytes=0, reason=refusal or 'use changed or unknown'))
                continue
            if dry_run:
                # Earlier preview rows count bytes this tree's size already includes.
                size -= sum(row.get('planned_bytes', 0) for row in rows
                            if inside(Path(row['path']), tree))
                rows.append(dict(path=str(tree), bytes=0, planned_bytes=max(0, size),
                                 reason='would remove clean remote-backed worktree'))
                continue
            # The delete itself is local: the tree leaves its place under the
            # lock after a re-check, and git forgets it by `worktree prune`
            # after it. An ended job's files go later, outside the lock: one
            # big tree held it past every waiter's LOCK_WAIT_S. --force removal was needed for ignored files only; the
            # clean status, stash and remote proof above precede both.
            with held(state):
                if (not real_directory(tree) or not (tree / '.git').is_file()
                        or busy(tree) is not False):
                    rows.append(dict(path=str(tree), bytes=0, reason='use changed or unknown'))
                    continue
                try:
                    if trigger in ENDED:
                        discard.aside(root, tree, owner=owner)
                    else:
                        shutil.rmtree(tree)
                except (OSError, ValueError) as error:
                    rows.append(dict(path=str(tree), bytes=0,
                                     reason=f'removal refused: {type(error).__name__}: {error}'))
                    continue
            if tree.exists():
                rows.append(dict(path=str(tree), bytes=0, reason='removal refused'))
                continue
            retire(root, owner, tree)
            run('--git-dir', common.stdout.strip(), 'worktree', 'prune')
            rows.append(dict(path=str(tree), bytes=size, reason='clean remote-backed worktree'))
    except (LockBusy, ProtectedPathUnknown) as error:
        rows.append(dict(path=str(root), bytes=0, reason='cleanup refused: ' + str(error)))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        rows.append(dict(path=str(root), bytes=0, reason='cleanup unknown: ' + type(error).__name__))
    if dry_run:
        for row in rows:
            log(f"cleanup preview: {row['path']} planned_bytes={row.get('planned_bytes', 0)} {row['reason']}")
        return rows
    for row in rows:
        log(f"cleanup {trigger}: {row['path']} bytes={row['bytes']} {row['reason']}")
    try:
        with held(state):
            with (state / 'events.jsonl').open('a') as receipt:
                for row in rows:
                    receipt.write(json.dumps(dict(at=time.time(), trigger=trigger, owner=owner, **row)) + '\n')
                receipt.flush()
                os.fsync(receipt.fileno())
            counter = state / 'bytes.json'
            try:
                totals = json.loads(counter.read_text()) if counter.exists() else {}
                totals[trigger] = int(totals.get(trigger, 0)) + sum(r['bytes'] for r in rows)
                fd, tmp = tempfile.mkstemp(dir=state)
                with os.fdopen(fd, 'w') as output:
                    json.dump(totals, output)
                os.replace(tmp, counter)
            except (OSError, ValueError, TypeError):
                log('cleanup counter unavailable; no invented total')
    except LockBusy as error:
        log(f'cleanup {trigger}: receipt and counter not written: {error}')
    if trigger in ENDED:
        for line in discard.finish(root, owner):
            log(f'cleanup {trigger}: {line}')
    return rows


def main(argv=None):
    """Read-only listing for explicitly declared paths; lifecycle hooks apply."""
    import argparse
    parser = argparse.ArgumentParser(
        description='Preview lifecycle cleanup without removing files or writing receipts')
    parser.add_argument('--root', type=Path, required=True, help='st state root')
    parser.add_argument('--owner', required=True)
    parser.add_argument('--tree', type=Path, action='append', default=[],
                        help='own declared worktree (repeatable)')
    parser.add_argument('--primary', type=Path, action='append', default=[],
                        help='primary checkout to retain')
    args = parser.parse_args(argv)
    cleanup(args.root, args.owner, args.tree, primary=args.primary, trigger='preview')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
