"""Recover job trees missed by historical ledger registration, retaining doubt."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import time

from . import event_cleanup, pr_preflight, worktree_storage


def inventory():
    roots = [Path(os.environ.get('GT_ROOT', Path.home() / 'gt')),
             Path(os.environ.get('WORKSPACE_ROOT', Path.home() / 'workspace'))]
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


def inspect_tree(tree, rec, run=event_cleanup.git):
    """Return the registered primary checkout only after all retention checks."""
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
    hashes['.claude/settings.local.json'] = rec.get('kit_settings_sha256')
    def kit(rel):
        """True when `rel` is proven st kit, False when unproven; raises when a
        projected kit file changed. One proof for untracked and ignored paths."""
        path = tree / rel
        if rel in projected:
            if fingerprint(tree, rel) != projected[rel]:
                raise ValueError('projected kit changed')
            return True
        if rel in eph.INSTRUCTION_FILES and eph._created_tooling_block(path):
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
    for entry in ignored.split('\0'):
        rel = entry.rstrip('/')
        if not rel or event_cleanup.derived(tree / rel) or rel.split('/')[0] in runtime:
            continue
        files = git('ls-files', '--others', '--ignored', '--exclude-standard', '-z', '--', entry)
        for name in files.split('\0'):
            if name and not kit(name):
                raise ValueError('ignored output is not known build debris')
    head = git('rev-parse', 'HEAD')
    if event_cleanup.fetch_repository(tree, run).returncode:
        raise ValueError('git proof unavailable: fetch')
    pushed = git('for-each-ref', '--contains=' + head, '--format=%(refname)',
                 'refs/remotes/origin/')
    if pushed:
        return primary, head
    if stashes:
        raise ValueError('stashed tree HEAD not contained in origin')
    default = git('symbolic-ref', '--quiet', 'refs/remotes/origin/HEAD')
    if not default.startswith('refs/remotes/origin/'):
        raise ValueError('default branch uncertain')
    landed = run('-C', tree, 'merge-base', '--is-ancestor', head, default)
    if landed.returncode != 0:
        if landed.returncode != 1:
            raise ValueError('ancestry uncertain')
        # Cherry-picks have different object IDs. Require every divergent patch
        # to be represented upstream; an empty or partial answer proves nothing.
        patches = git('cherry', default, head).splitlines()
        if not patches or any(not p.startswith('- ') for p in patches):
            raise ValueError('commits not landed on default branch')
    return primary, head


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
        current = eph.read(root, name)
        if orphan:
            if current is not None:
                raise ValueError('ledger record appeared')
            return
        if current is None or current.get('state') != eph.DONE or current.get('uid_binding'):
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
        eph.write(root, current)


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
    from . import ephemeral as eph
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
    # The budget starts after the brief state read: waiting on another lock
    # holder is not work, and must not spend this pass's trees.
    deadline = clock() + budget_s
    attempted = 0
    for tree in trees:
        rec = eph.read(root, tree.name)
        label = f'{tree.name}: orphan worktree {tree}'
        orphan = rec is None
        if orphan:
            rec = {'name': tree.name}
        if not orphan and (rec.get('state') != eph.DONE or rec.get('uid_binding')):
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
            from .workspace_preservation import guard, retire
            refusal = guard(root, tree.name, tree, run=event_cleanup.git, rec=rec,
                            attempt_rescue=not dry_run)
            if refusal:
                raise ValueError(refusal)
            from .stash_retention import kit_stashes, retain_stashes
            stashes = kit_stashes(tree)
            primary, head = inspect_tree(tree, rec)
            if event_cleanup.in_use(tree) is not False:
                raise ValueError('worktree in use or process state unknown')
            if dry_run:
                suffix = '; retain kit-only stash bundle' if stashes else ''
                out.append(label + ': would remove (unchanged and landed' + suffix + ')')
                continue
            _claim(root, tree.name, orphan)
            claimed = True
            # Repeat source, commit and process observations before force:
            # force is needed solely for the accepted projected job kit.
            # Inside a tend reap the remote half of this proof reuses the
            # pass's one fetch per repository, so it can be up
            # to one pass old, not seconds. Accepted: HEAD of an ended tree
            # does not move, and the local re-checks here are fresh.
            if inspect_tree(tree, rec) != (primary, head) or event_cleanup.in_use(tree) is not False:
                raise ValueError('worktree changed or in use')
            bundle = retain_stashes(root, tree, stashes)
            if stashes and (kit_stashes(tree) != stashes
                    or inspect_tree(tree, rec) != (primary, head)
                    or event_cleanup.in_use(tree) is not False):
                raise ValueError('worktree or stash changed after retention')
            refusal = guard(root, tree.name, tree, run=event_cleanup.git, rec=rec, attempt_rescue=False)
            if refusal:
                raise ValueError(refusal)
            result = event_cleanup.git('-C', primary, 'worktree', 'remove', '--force', tree)
            if result.returncode or tree.exists():
                raise ValueError('git removal unproved')
            retire(root, tree.name, tree)
            pruned = event_cleanup.git('-C', primary, 'worktree', 'prune')
            claimed = False
            line = label + (': removed; prune unproved' if pruned.returncode else
                            ': removed' + (f'; stash bundle {bundle}' if bundle else ''))
            try:
                _settle(root, tree.name, orphan, None if pruned.returncode else dict(
                    workspace=str(tree), worktree_of=str(primary), result='removed orphan'))
            except (OSError, ValueError) as error:
                line += f'; ledger not updated ({error})'
            out.append(line)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            out.append(label + ': kept (' + str(error) + ')')
        finally:
            if claimed:
                try:
                    _settle(root, tree.name, orphan)
                except (OSError, ValueError) as error:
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
        except OSError as error:
            out.append(f'job worktree sweep state not saved ({type(error).__name__}); '
                       'attempt times may be stale next pass')
    if deferred:
        out.append(f'job worktrees: {deferred} kept tree(s) deferred to a later pass '
                   f'(re-tried at most every {int(interval_s)}s, {ORPHAN_BATCH} trees or {int(budget_s)}s per pass)')
    return out
