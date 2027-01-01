"""Recover job trees missed by historical ledger registration, retaining doubt."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import time

from . import event_cleanup, pr_preflight, worktree_storage


def inventory():
    from .workspace import checkout_roots
    # Job trees are cut beside their checkout, so a declared checkout root
    # holds <repo>-wt containers the two fixed roots never see.
    roots = [Path(os.environ.get('GT_ROOT', Path.home() / 'gt')),
             Path(os.environ.get('WORKSPACE_ROOT', Path.home() / 'workspace')),
             *checkout_roots()]
    storage = worktree_storage.configured_root()
    if storage is not None:
        roots.append(storage)
    for root in dict.fromkeys(roots):
        if not root.exists():
            continue
        for container in sorted(root.iterdir()):
            if not container.name.endswith('-wt') or not event_cleanup.real_directory(container):
                continue
            for tree in sorted(container.iterdir()):
                from .ephemeral import is_ephemeral_name
                if is_ephemeral_name(tree.name):
                    yield tree


# What setuptools writes into <name>.egg-info when a project is installed.
EGG_INFO_FILES = {'PKG-INFO', 'SOURCES.txt', 'dependency_links.txt', 'entry_points.txt',
                  'namespace_packages.txt', 'not-zip-safe', 'requires.txt', 'top_level.txt',
                  'zip-safe'}


def install_metadata(path):
    """Metadata an install generated: `<name>.egg-info` beside the project file,
    holding only regular files that setuptools writes.

    This releases a WHOLE ended tree and is not part of event_cleanup.derived:
    that one also empties trees that stay, where an editable install still
    reads this directory."""
    path = Path(path)
    if (not path.name.endswith('.egg-info') or not event_cleanup.real_directory(path)
            or not any((path.parent / name).is_file()
                       for name in ('pyproject.toml', 'setup.py', 'setup.cfg'))):
        return False
    files = list(path.iterdir())
    return (path / 'PKG-INFO') in files and all(
        f.name in EGG_INFO_FILES and f.is_file() and not f.is_symlink() for f in files)


def under_derived(tree, rel, folders):
    """True when `rel` is known build output, or lies in one of `folders` (the
    folders git listed as ignored) that is. A cache that carries its own
    `.gitignore` of `*` (pytest writes one into .pytest_cache/) is listed by
    git folder first and then file by file, and the files' own names are not
    cache names: an ended tree that held nothing else was kept for ever. Only
    a listed folder counts, so a tracked `book/` source folder beside its
    book.toml never releases what lies in it."""
    if event_cleanup.derived(Path(tree) / rel):
        return True
    for folder in folders:
        path = Path(tree) / folder
        if (rel.startswith(folder + '/') and event_cleanup.derived(path)
                and event_cleanup.real_directory(path)):
            return True
    return False


ORPHAN_MIN_AGE_S = 24 * 60 * 60
SETTINGS = '.claude/settings.local.json'


def _orphan_settings(root, tree, run, now):
    import json
    from . import ephemeral as eph
    if not eph.is_ephemeral_name(tree.name):
        raise ValueError('invalid job name')
    try:
        with eph._ledger_directory(root, eph.ledger_dir(root) / tree.name):
            pass
    except OSError as error:
        raise ValueError('job directory missing or unsafe') from error
    if now - tree.stat().st_mtime < ORPHAN_MIN_AGE_S:
        raise ValueError('worktree too young (under 24 hours)')
    # Expand ignored directories so a second file cannot hide under .claude/.
    status = run('-C', tree, 'status', '--porcelain', '--ignored', '-uall',
                 '--ignore-submodules=none', '-z')
    if status.returncode or status.stdout != f'!! {SETTINGS}\0':
        raise ValueError('unexpected worktree status (expected only ignored settings)')
    path = tree / SETTINGS
    if not event_cleanup.real_directory(path.parent) or path.is_symlink() or not path.is_file():
        raise ValueError('unsafe settings path')
    # The repository, PR and item used by attended_settings died with
    # the ledger. Accept only the initial permissions document it emits.
    def unique_keys(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('duplicate key')
        return obj

    body = path.read_bytes()
    try:
        data = json.loads(body, object_pairs_hook=unique_keys)
    except (ValueError, RecursionError) as error:
        raise ValueError('settings changed (invalid JSON)') from error
    permissions = data.get('permissions') if isinstance(data, dict) else None
    if (not isinstance(permissions, dict) or set(data) != {'permissions'}
            or set(permissions) != {'allow', 'deny'}
            or not all(isinstance(rules, list) and all(isinstance(rule, str) for rule in rules)
                       for rules in permissions.values())):
        raise ValueError('settings changed (unexpected permissions document)')
    return hashlib.sha256(body).hexdigest()


def _submodules(tree, run):
    """True when the tree has submodules, whose own commits no check here reads.

    Git refused to remove such a tree without --force; a rename does not ask git."""
    index = run('-C', tree, 'ls-files', '--stage', '-z')
    gitdir = run('-C', tree, 'rev-parse', '--path-format=absolute', '--git-dir')
    if index.returncode or gitdir.returncode:
        raise ValueError('git proof unavailable: submodules')
    return (any(row.startswith('160000 ') for row in index.stdout.split('\0'))
            or (Path(gitdir.stdout.strip()) / 'modules').exists())


def inspect_tree(tree, rec, run=event_cleanup.git, *, orphan=False, root=None, now=None):
    """Prove the primary checkout, HEAD and owned kit stashes together."""
    def git(*args):
        result = run('-C', tree, *args)
        if result.returncode:
            raise ValueError('git proof unavailable: ' + args[0])
        return result.stdout.strip()

    if not event_cleanup.real_directory(tree) or not (tree / '.git').is_file():
        raise ValueError('not a real linked worktree')
    if git('symbolic-ref', '--quiet', '--short', 'HEAD') != 'wt/' + rec['name']:
        raise ValueError('branch changed')
    listing = git('worktree', 'list', '--porcelain').split('\n\n')
    entry = next((e for e in listing if e.splitlines() and e.splitlines()[0] == f'worktree {tree}'), '')
    if not entry or '\nlocked' in entry:
        raise ValueError('unregistered or locked worktree')
    primary = Path(listing[0].splitlines()[0].removeprefix('worktree '))
    if primary == tree or not event_cleanup.real_directory(primary):
        raise ValueError('primary checkout unavailable')
    common = git('rev-parse', '--path-format=absolute', '--git-common-dir')
    source = run('-C', primary, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    if source.returncode or source.stdout.strip() != common:
        raise ValueError('source identity uncertain')
    from .stash_retention import kit_stashes
    stashes = kit_stashes(tree, run=run)
    # Use the same source/kit distinction as publication and committed validation.
    # Changes outside the projected tooling block always retain the worktree.
    pr_preflight.require_clean_source(tree)
    from . import ephemeral as eph
    from .kit_projection import read, fingerprint, RUNTIME_DIRS
    from .tooling import RECEIPT as TOOLING_RECEIPT
    projected = read(tree)
    hashes = dict(rec.get('kit_files_sha256') or {})
    hashes['.mcp.json'] = rec.get('kit_mcp_sha256')
    # A repository that tracks .mcp.json gets the job's MCP in the shadow file
    # (workspace_kit.mcp_path); the same recorded hash proves it.
    from .workspace_kit import MCP_SHADOW
    hashes[MCP_SHADOW] = rec.get('kit_mcp_sha256')
    hashes[SETTINGS] = rec.get('kit_settings_sha256')
    if orphan:
        hashes[SETTINGS] = _orphan_settings(root, tree, run, now)

    def kit(rel):
        """True when `rel` is proven st kit, False when unproven; raises when a
        projected kit file changed. One proof for untracked and ignored paths."""
        path = tree / rel
        if rel in eph.INSTRUCTION_FILES:
            return event_cleanup.projected_instructions(tree, '?? ' + rel)
        if rel in projected:
            if fingerprint(tree, rel) != projected[rel]:
                raise ValueError('projected kit changed')
            return True
        if (rel.startswith(('.agents/skills/', '.claude/skills/'))
                and path.is_symlink() and not path.resolve().is_relative_to(tree.resolve())):
            return True
        if rel == TOOLING_RECEIPT:
            return _tooling_receipt_proven(tree)
        want = hashes.get(rel)
        return bool(want) and not path.is_symlink() and hashlib.sha256(path.read_bytes()).hexdigest() == want

    runtime = {'.work'} | RUNTIME_DIRS  # Mutable provisioning receipts and runtime hook ledgers.
    extra = git('ls-files', '--others', '--exclude-standard', '-z')
    for rel in extra.split('\0'):
        if rel and rel.split('/')[0] not in runtime and not kit(rel):
            raise ValueError('untracked output or unproven projected kit')
    # st's own kit is gitignored in many repositories, so it comes back here
    # too (2026-12-12: ~860 orphan trees kept on .agents/.bobbin/.claude/
    # .mcp.json/.shantytown-tooling.json/.work alone). The same proof applies,
    # file by file; anything else ignored keeps the tree unless event_cleanup.derived.
    ignored = git('ls-files', '--others', '--ignored', '--exclude-standard', '--directory', '-z')
    folders = [entry.rstrip('/') for entry in ignored.split('\0') if entry.endswith('/')]
    for entry in ignored.split('\0'):
        rel = entry.rstrip('/')
        if (not rel or under_derived(tree, rel, folders) or install_metadata(tree / rel)
                or rel.split('/')[0] in runtime):
            continue
        files = git('ls-files', '--others', '--ignored', '--exclude-standard', '-z', '--', entry)
        for name in files.split('\0'):
            if name and not kit(name):
                raise ValueError('ignored output is not known build debris')
    head = git('rev-parse', 'HEAD')
    if event_cleanup.fetch_repository(tree, run).returncode:
        raise ValueError('git proof unavailable: fetch')
    if not event_cleanup.remote_contains(tree, run, 'origin', head):
        raise ValueError('HEAD not contained in a verified origin branch')
    return primary, head, stashes, hashes[SETTINGS]


ORPHAN_BUDGET_S = 30
ORPHAN_BATCH = 32


def _tooling_receipt_proven(tree):
    """st's tooling receipt (tooling.RECEIPT) records only the skill links it
    projected: exactly {"skills": {name: target}}, every target outside the
    tree, and every skill link present in the tree pointing at its target."""
    import json
    import re
    from .tooling import RECEIPT as TOOLING_RECEIPT
    try:
        data = json.loads((tree / TOOLING_RECEIPT).read_text())
    except (OSError, ValueError):
        return False
    if (tree / TOOLING_RECEIPT).is_symlink() or not isinstance(data, dict) \
            or set(data) != {'skills'} or not isinstance(data['skills'], dict):
        return False
    root = tree.resolve()
    for name, target in data['skills'].items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not isinstance(target, str):
            return False
        if Path(target).is_relative_to(root) or not Path(target).is_absolute():
            return False
        for harness in ('.claude', '.agents'):
            link = tree / harness / 'skills' / name
            if (link.exists() or link.is_symlink()) and (
                    not link.is_symlink() or str(link.readlink()) != target):
                return False
    return True


def _claim(root, name, orphan):
    """Under the ledger lock, briefly: re-read the record and mark it reaping.

    The decision was made outside the lock; a record that appeared, left DONE,
    gained a binding or is being reaped by a live process refuses."""
    import os
    import time
    from . import ephemeral as eph
    with eph.lock(root):
        if orphan:
            if eph.read(root, name) is not None:
                raise ValueError('ledger record appeared')
            return
        current = eph._read_ended(root, eph.record_path(root, name), repair=True)
        if current.get('uid_binding'):
            raise ValueError('job state changed')
        mark = current.get('worktree_reaping') or {}
        if mark.get('pid') not in (None, os.getpid()) and eph._pid_alive(mark.get('pid')):
            raise ValueError(f"reap in progress by pid {mark['pid']}")
        current['worktree_reaping'] = dict(pid=os.getpid(), at=time.time())
        eph.write(root, current)


def _settle(root, name, orphan, teardown=None):
    """Under the ledger lock, briefly: clear the mark and record the result."""
    if orphan:
        return
    from . import ephemeral as eph
    with eph.lock(root):
        current = eph.read(root, name)
        if current is None:
            return
        current.pop('worktree_reaping', None)
        if teardown:
            current.setdefault('worktree_teardowns', []).append(teardown)
            current['worktree_sweep'] = dict(workspace=teardown['workspace'],
                                             result=teardown['result'], at=time.time())
        eph.write(root, current)


def _note_kept(root, name, tree, result):
    """Record the sweep's latest word on a tree it kept.

    Only the end-of-job text and a removal were stored, so `st agent spawn
    --list` went on saying "kept ... process state unknown" for a tree the
    sweep had kept for a different reason ever since. One entry per job,
    replaced, and written only when the reason changes."""
    from . import ephemeral as eph
    with eph.lock(root):
        current = eph.read(root, name)
        if current is None or current.get('state') != eph.DONE:
            return
        last = current.get('worktree_sweep') or {}
        if last.get('workspace') == str(tree) and last.get('result') == result:
            return
        current['worktree_sweep'] = dict(workspace=str(tree), result=result, at=time.time())
        eph.write(root, current)


# Recordless trees need a separate place for the latest refusal shown by --list.
DECISIONS = 'orphan-decisions.json'


def operator_decisions(root) -> dict:
    """Tree path -> reason for each kept orphan; unreadable is empty."""
    import json
    try:
        data = json.loads((Path(root) / 'cleanup' / DECISIONS).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def render_operator_decisions(root) -> list[str]:
    """Lines for `st agent spawn --list`: one per orphan tree still on disk."""
    return [f"{Path(path).name:<20} orphan  no job record · worktree kept ({reason}) · {path}"
            for path, reason in sorted(operator_decisions(root).items())
            if Path(path).exists()]


# Attempt times replace the rotation cursor so a small pool of held trees
# does not repeat expensive Git checks on every pass.
SWEEP_STATE = 'worktree-sweep.json'


def _sweep_state(root) -> dict:
    """Last attempt per tree path; unreadable state means nothing was tried."""
    import json
    try:
        data = json.loads((Path(root) / 'cleanup' / SWEEP_STATE).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)}


def _save_sweep_state(root, tried: dict) -> None:
    import json
    from .workspace_preservation import _save
    state = Path(root) / 'cleanup'
    state.mkdir(parents=True, exist_ok=True)
    _save(state / SWEEP_STATE, tried)


def reap_worktrees(root, *, pane_alive, dry_run=False, now=None, clock=None,
                   interval_s=None, budget_s=None):
    """Remove ended job trees. The ledger lock is the spawn admission lock, so
    it is held only to read the attempt times, to claim a record, to record a
    result and to save the attempt times: every decision, rescue push, fetch,
    stash bundle and removal runs outside it (2026-12-12: holding it across the
    whole pass queued spawns behind the reap)."""
    from . import discard, ephemeral as eph, job_caller
    if not dry_run and (why := job_caller.refusal(root, "clean up job worktrees")):
        return ['job worktrees: refused: ' + why]
    now = time.time() if now is None else now
    clock = time.monotonic if clock is None else clock
    interval_s = eph.SWEEP_INTERVAL_S if interval_s is None else interval_s
    budget_s = ORPHAN_BUDGET_S if budget_s is None else budget_s
    out = []
    try:
        trees = list(dict.fromkeys(inventory()))
    except (OSError, ValueError) as error:
        return ['job worktree inventory unknown: ' + str(error)]
    deferred = 0
    with eph.lock(root):
        tried = _sweep_state(root)
    # Forget trees that are gone, so the state stays the size of the pool.
    present = {str(tree) for tree in trees}
    tried = {path: at for path, at in tried.items() if path in present and at <= now}
    # Never tried first, then least recently tried: a held tree goes to the back.
    trees.sort(key=lambda tree: tried.get(str(tree), float('-inf')))
    attempts = {}
    decided = {}  # orphan tree -> refusal reason, or None once it is not one
    # The budget starts after the brief state read: waiting on another lock
    # holder is not work, and must not spend this pass's trees.
    deadline = clock() + budget_s
    attempted = 0
    for tree in trees:
        label = f'{tree.name}: orphan worktree {tree}'
        # Only a missing file can authorize the orphan path. A refused
        # record must never look like a job with no ledger history.
        orphan = False
        try:
            path = eph.record_path(root, tree.name)
            rec = eph._read_ended(root, path)
        except FileNotFoundError:
            orphan = True
            rec = {'name': tree.name}
        except eph._RECORD_ERRORS as error:
            out.append(label + f': skipped ({type(error).__name__})')
            continue
        if rec is None or rec.get('uid_binding'):
            out.append(label + ': kept (live or bound job)')
            continue
        last = tried.get(str(tree))
        if not dry_run and ((last is not None and now - last < interval_s)
                            or attempted >= ORPHAN_BATCH or clock() >= deadline):
            deferred += 1
            continue
        attempted += 1
        attempts[str(tree)] = now
        claimed = False
        try:
            if pane_alive('st-' + tree.name) is not False:
                raise ValueError('pane termination uncertain')
            if (Path(root) / 'crew' / (tree.name + '.json')).exists():
                raise ValueError('crew card present')
            if not orphan and not dry_run:
                with eph.lock(root):
                    rec = eph._read_ended(root, path, repair=True)
                    if rec.get('uid_binding'):
                        raise ValueError('job binding changed')
            from .workspace_preservation import guard, retire
            refusal = guard(root, tree.name, tree, run=event_cleanup.git, rec=rec,
                            attempt_rescue=not dry_run and not orphan)
            if refusal:
                raise ValueError(refusal)
            from .stash_retention import retain_stashes

            def inspect():
                return inspect_tree(tree, rec, orphan=orphan, root=root, now=now)

            identity = event_cleanup.directory_identity(tree)
            proof = inspect()
            primary, _, stashes, settings_hash = proof
            if (use := event_cleanup.in_use(tree)) is not False:
                raise ValueError('worktree in use' if use else 'worktree process state unknown')
            if dry_run:
                suffix = '; retain kit-only stash bundle' if stashes else ''
                out.append(label + ': would remove (unchanged and landed' + suffix + ')')
                continue
            _claim(root, tree.name, orphan)
            claimed = True
            # Repeat source, commit and process observations before force:
            # force is needed solely for the accepted projected job kit.
            # A pass shares its fetch, but a branch can disappear between
            # trees. Recheck the advertised tip even on a cached fetch.
            if inspect() != proof or event_cleanup.in_use(tree) is not False:
                raise ValueError('worktree changed or in use')
            bundle = retain_stashes(root, tree, stashes)
            if stashes and (inspect() != proof
                            or event_cleanup.in_use(tree) is not False):
                raise ValueError('worktree or stash changed after retention')
            refusal = guard(root, tree.name, tree, run=event_cleanup.git, rec=rec, attempt_rescue=False)
            if refusal:
                raise ValueError(refusal)
            if orphan:
                if _submodules(tree, event_cleanup.git):
                    raise ValueError('submodules present')
                # The ignored files go with the tree. The preservation check
                # above can take time and ignores them.
                if _orphan_settings(root, tree, event_cleanup.git, now) != settings_hash:
                    raise ValueError('settings changed during sweep')
                if (use := event_cleanup.in_use(tree)) is not False:
                    raise ValueError('worktree in use' if use else 'worktree process state unknown')
                _claim(root, tree.name, orphan)
                # The process probe and claim can both outlive the last inventory.
                if _orphan_settings(root, tree, event_cleanup.git, now) != settings_hash:
                    raise ValueError('settings changed during sweep')
            # `git worktree remove` deleted the files here, before the crew
            # restarts, and its time limit left a big tree half deleted, which no
            # later pass could judge. Moved away whole, the files can go later.
            discard.aside(root, tree, owner=tree.name, identity=identity)
            retire(root, tree.name, tree)
            pruned = event_cleanup.git('-C', primary, 'worktree', 'prune')
            claimed = False
            decided[str(tree)] = None
            line = label + (': removed; prune unproved' if pruned.returncode else
                            ': removed' + (f'; stash bundle {bundle}' if bundle else ''))
            try:
                _settle(root, tree.name, orphan, None if pruned.returncode else dict(
                    workspace=str(tree), worktree_of=str(primary), result='removed orphan'))
            except eph._RECORD_ERRORS as error:
                line += f'; ledger not updated ({error})'
            out.append(line)
            out += discard.finish(root, tree.name)
        except (*eph._RECORD_ERRORS, subprocess.SubprocessError) as error:
            kept = 'kept (' + str(error) + ')'
            out.append(label + ': ' + kept)
            if not dry_run:
                if orphan:
                    decided[str(tree)] = str(error)
                else:
                    try:
                        _note_kept(root, tree.name, tree, kept)
                    except eph._RECORD_ERRORS as note_error:
                        out.append(label + f': sweep result not recorded ({note_error})')
        finally:
            if claimed:
                try:
                    _settle(root, tree.name, orphan)
                except eph._RECORD_ERRORS as error:
                    out.append(label + f': reaping mark not cleared ({error})')
    if not dry_run:
        try:
            # Re-read under the lock and keep the later time per tree, so a
            # concurrent reaper's attempts are not lost to this pass's view.
            with eph.lock(root):
                merged = _sweep_state(root)
                for path, at in {**tried, **attempts}.items():
                    merged[path] = max(at, merged.get(path, at))
                _save_sweep_state(root, {path: at for path, at in merged.items()
                                         if Path(path).exists()})
                if decided or (Path(root) / 'cleanup' / DECISIONS).exists():
                    from .workspace_preservation import _save
                    named = operator_decisions(root)
                    for path, reason in decided.items():
                        if reason is None:
                            named.pop(path, None)
                        else:
                            named[path] = reason
                    _save(Path(root) / 'cleanup' / DECISIONS,
                          {path: why for path, why in named.items() if Path(path).exists()})
        except OSError as error:
            out.append(f'job worktree sweep state not saved ({type(error).__name__}); '
                       'attempt times may be stale next pass')
    if deferred:
        out.append(f'job worktrees: {deferred} kept tree(s) deferred to a later pass '
                   f'(re-tried at most every {int(interval_s)}s, {ORPHAN_BATCH} trees or {int(budget_s)}s per pass)')
    return out
