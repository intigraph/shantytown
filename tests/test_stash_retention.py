"""Real Git preservation and refusal controls for stash-aware job reclamation."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from shantytown import ephemeral as eph, ephemeral_worktrees as ew, event_cleanup
from shantytown import stash_retention as sr
from shantytown.tooling import BEGIN, END


def git(tree, *args, check=True):
    return subprocess.run(['git', '-C', str(tree), '-c', 'user.name=Fixture',
                           '-c', 'user.email=fixture@example.invalid', *args],
                          check=check, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def project(tmp_path, monkeypatch):
    primary = tmp_path / 'project'
    primary.mkdir()
    git(primary, 'init', '-q')
    (primary / 'AGENTS.md').write_text('Reviewed instructions\n')
    (primary / 'source.txt').write_text('source\n')
    git(primary, 'add', '.')
    git(primary, 'commit', '-qm', 'base')
    remote = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '--bare', '-q', str(remote)], check=True)
    git(primary, 'remote', 'add', 'origin', str(remote))
    git(primary, 'push', '-q', 'origin', 'HEAD:main')
    tree = tmp_path / 'project-wt' / 'eph-task-abcdef'
    git(primary, 'worktree', 'add', '-qb', 'wt/' + tree.name, str(tree))
    root = tmp_path / 'state'
    root.mkdir()
    monkeypatch.setattr(ew, 'inventory', lambda: iter([tree]))
    monkeypatch.setattr(event_cleanup, 'in_use', lambda _: False)
    return root, primary, tree


def stash(tree, *, staged=False, source=False, untracked=False):
    (tree / 'AGENTS.md').write_text('Reviewed instructions\n' + BEGIN + '\nprojected kit\n' + END + '\n')
    if staged:
        git(tree, 'add', 'AGENTS.md')
    if source:
        (tree / 'source.txt').write_text('valuable source change\n')
    if untracked:
        (tree / 'private.txt').write_text('valuable untracked output\n')
    git(tree, 'stash', 'push', '-qu')
    return git(tree, 'rev-parse', 'refs/stash')


@pytest.mark.parametrize('staged', [False, True])
def test_reaper_retains_stashes_and_explicit_export_restores_every_stash(project, staged, tmp_path):
    root, primary, tree = project
    oids = [stash(tree, staged=staged)]
    # Reflog older stashes are not ancestors of refs/stash: both need export.
    (tree / 'AGENTS.md').write_text('Reviewed instructions\n' + BEGIN + '\nsecond kit\n' + END + '\n')
    git(tree, 'stash', 'push', '-q')
    oids.insert(0, git(tree, 'rev-parse', 'refs/stash'))
    listing = git(primary, 'stash', 'list')
    preview = ew.reap_worktrees(root, pane_alive=lambda _: False, dry_run=True)
    assert 'workspace retained: stashes' in preview[0]
    assert not (root / 'retained-stashes').exists()
    results = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert 'workspace retained: stashes' in results[0] and tree.exists()
    assert git(primary, 'stash', 'list') == listing
    bundle = Path(sr.retain_stashes(root, tree, sr.kit_stashes(tree)))
    recovery = tmp_path / 'recovered.git'
    recovery.mkdir()
    git(recovery, 'init', '--bare', '-q')
    git(recovery, 'fetch', '-q', str(bundle), '+refs/retained/*:refs/retained/*')
    for oid in oids:
        assert 'projected kit' in git(recovery, 'show', oids[-1] + ':AGENTS.md')
        git(recovery, 'cat-file', '-e', oid + '^2^{tree}')
    assert bundle.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('case', ['source', 'untracked', 'outside-block', 'unpushed',
                                  'index-source', 'live-pane', 'unknown-process', 'crew-card'])
def test_nonkit_or_unproved_tree_is_kept(project, case, monkeypatch):
    root, primary, tree = project
    if case == 'unpushed':
        (tree / 'source.txt').write_text('committed but private')
        git(tree, 'add', '.')
        git(tree, 'commit', '-qm', 'unpublished')
    if case == 'index-source':
        (tree / 'source.txt').write_text('index only')
        git(tree, 'add', 'source.txt')
        (tree / 'source.txt').write_text('source\n')
    if case == 'outside-block':
        (tree / 'AGENTS.md').write_text('New reviewed instructions\n')
        git(tree, 'stash', 'push', '-q')
    else:
        stash(tree, source=case == 'source', untracked=case == 'untracked')
    if case == 'crew-card':
        (root / 'crew').mkdir()
        (root / 'crew' / (tree.name + '.json')).write_text('{}')
    if case == 'unknown-process':
        monkeypatch.setattr(event_cleanup, 'in_use', lambda _: None)
    listing = git(primary, 'stash', 'list')
    result = ew.reap_worktrees(root, pane_alive=lambda _: case == 'live-pane')
    assert 'kept' in result[0] and tree.exists()
    assert git(primary, 'stash', 'list') == listing
    assert not (root / 'retained-stashes').exists()


def test_one_nonkit_older_stash_blocks_all(project):
    root, _, tree = project
    stash(tree, source=True)
    stash(tree)
    with pytest.raises(ValueError, match='source changes'):
        sr.kit_stashes(tree)
    assert 'kept' in ew.reap_worktrees(root, pane_alive=lambda _: False)[0]


@pytest.mark.parametrize('failure', ['export', 'corruption', 'unsafe-directory', 'stash-race'])
def test_retention_failure_never_removes_tree(project, monkeypatch, failure):
    root, primary, tree = project
    stash(tree)
    if failure == 'unsafe-directory':
        (root / 'retained-stashes').symlink_to(primary, target_is_directory=True)
    elif failure == 'export':
        monkeypatch.setattr(sr, 'retain_stashes', lambda *a: (_ for _ in ()).throw(ValueError('export failed')))
    elif failure == 'corruption':
        path = Path(sr.retain_stashes(root, tree, sr.kit_stashes(tree)))
        path.write_bytes(b'not a git bundle')
    else:
        retain = sr.retain_stashes
        def race(*args):
            value = retain(*args)
            stash(tree, source=True)
            return value
        monkeypatch.setattr(sr, 'retain_stashes', race)
    assert 'kept' in ew.reap_worktrees(root, pane_alive=lambda _: False)[0]
    assert tree.exists()


def test_reuses_only_independently_verified_bundle(project):
    root, _, tree = project
    stash(tree)
    oids = sr.kit_stashes(tree)
    first = sr.retain_stashes(root, tree, oids)
    assert sr.retain_stashes(root, tree, oids) == first
    receipt = Path(first).with_name('receipt.json')
    data = json.loads(receipt.read_text())
    assert data['stashes'] == list(oids)
    data['stashes'] = []
    receipt.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='receipt mismatch'):
        sr.retain_stashes(root, tree, oids)


@pytest.mark.parametrize('state,bound', [(eph.LIVE, False), (eph.LAUNCHING, False), (eph.DONE, True)])
def test_live_or_bound_ledger_is_not_released(project, monkeypatch, state, bound):
    root, _, tree = project
    stash(tree)
    record = dict(name=tree.name, state=state)
    if bound:
        record['uid_binding'] = {'uid': 12345}
    monkeypatch.setattr(eph, 'read', lambda *a: record)
    assert 'kept (live or bound job)' in ew.reap_worktrees(root, pane_alive=lambda _: False)[0]
    assert tree.exists() and not (root / 'retained-stashes').exists()


def test_projected_untracked_bytes_exported_with_third_parent(project):
    root, primary, tree = project
    # Model an old runtime-only stash. It is binary data, preserved byte-for-byte.
    runtime = tree / '.bobbin'
    runtime.mkdir()
    (runtime / 'state.bin').write_bytes(b'\x00\xff\r\nledger')
    git(tree, 'stash', 'push', '-qu')
    oid = git(tree, 'rev-parse', 'refs/stash')
    assert sr.kit_stashes(tree) == (oid,)
    bundle = sr.retain_stashes(root, tree, (oid,))
    recovered = root / 'recovered.git'
    recovered.mkdir()
    git(recovered, 'init', '--bare', '-q')
    git(recovered, 'fetch', '-q', bundle, '+refs/retained/*:refs/retained/*')
    result = subprocess.run(['git', '-C', str(recovered), 'show', oid + '^3:.bobbin/state.bin'],
                            capture_output=True, check=True)
    assert result.stdout == b'\x00\xff\r\nledger'


def test_crlf_source_change_cannot_hide_in_tooling_normalization(project):
    _, _, tree = project
    (tree / 'AGENTS.md').write_text('Reviewed instructions\nSecond source line\n')
    git(tree, 'add', 'AGENTS.md')
    git(tree, 'commit', '-qm', 'two source lines')
    git(tree, 'push', '-q', 'origin', 'HEAD:topic')
    (tree / 'AGENTS.md').write_bytes(b'Reviewed instructions\r\nSecond source line\n' + BEGIN.encode() + b'\nkit\n' + END.encode() + b'\n')
    git(tree, 'stash', 'push', '-q')
    with pytest.raises(ValueError, match='outside tooling block'):
        sr.kit_stashes(tree)


def test_another_branchs_stash_does_not_pin_an_orphan_tree(project):
    """The shared repository's stash list held every orphan tree of a repo
    (2026-12-12: one lead's stash on another branch kept ~490 aegis trees)."""
    root, primary, tree = project
    (primary / 'source.txt').write_text('a lead keeps this on another branch\n')
    git(primary, 'stash', 'push', '-qm', 'lead work on another branch')
    listing = git(primary, 'stash', 'list')
    assert listing and git(tree, 'stash', 'list') == listing  # visible from the tree
    assert sr.kit_stashes(tree) == ()
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith(': removed') and not tree.exists()
    assert git(primary, 'stash', 'list') == listing  # the foreign stash is untouched
    assert not (root / 'retained-stashes').exists()


def test_the_trees_own_source_stash_still_keeps_it_beside_a_foreign_one(project):
    root, primary, tree = project
    (primary / 'source.txt').write_text('foreign\n')
    git(primary, 'stash', 'push', '-q')
    stash(tree, source=True)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert 'kept' in result[0] and tree.exists()


@pytest.mark.parametrize('subject, branch, head, own', [
    ('WIP on wt/eph-task-1: abc1234 x', 'wt/eph-task-1', 'abc1234f', True),
    ('On wt/eph-task-1: named', 'wt/eph-task-1', 'abc1234f', True),
    ('On dearing/ycp-review: kept for a cycle', 'wt/eph-task-1', 'abc1234f', False),
    ('WIP on wt/eph-task-10: abc1234 x', 'wt/eph-task-1', 'abc1234f', False),
    ('WIP on (no branch): abc1234 x', '', 'abc1234ffff', True),
    ('WIP on (no branch): 9999999 x', '', 'abc1234ffff', False),
    ('On (no branch): named', '', 'abc1234ffff', None),
    ('WIP on main: abc1234 x', '', 'abc1234ffff', False),
])
def test_stash_ownership_by_subject(subject, branch, head, own):
    from shantytown.fleet_storage import stash_is_own
    assert stash_is_own(subject, branch, head) is own


def test_detached_tree_owns_the_stash_taken_on_its_head(project):
    _, primary, tree = project
    git(tree, 'checkout', '-q', '--detach')
    (tree / 'source.txt').write_text('detached work\n')
    git(tree, 'stash', 'push', '-q')
    from shantytown.fleet_storage import own_stash
    assert own_stash(tree) == 'stash'
    git(primary, 'commit', '-q', '--allow-empty', '-m', 'move primary')
    git(primary, 'checkout', '-q', '--detach')
    git(tree, 'commit', '-q', '--allow-empty', '-m', 'move the detached tree')
    assert own_stash(tree) == ''  # the stash names a HEAD this tree has left


def _ignored_kit(root, primary, tree, tmp_path, *, record=True):
    """st's kit as a repository that gitignores it sees it (2026-12-12: ~860
    orphan trees kept on exactly these paths)."""
    import hashlib
    with (primary / '.git' / 'info' / 'exclude').open('a') as exclude:
        exclude.write('.agents/\n.bobbin/\n.claude/\n.mcp.json\n.shantytown-tooling.json\n'
                      '.work/\nunknown-output/\n')
    skills = tmp_path / 'skills-src' / 'bobbin'
    skills.mkdir(parents=True)
    for harness in ('.claude', '.agents'):
        (tree / harness / 'skills').mkdir(parents=True)
        (tree / harness / 'skills' / 'bobbin').symlink_to(skills)
    (tree / '.claude' / 'settings.local.json').write_text('{"settings": 1}')
    (tree / '.mcp.json').write_text('{"mcpServers": {}}')
    (tree / '.shantytown-tooling.json').write_text(json.dumps({'skills': {'bobbin': str(skills)}}))
    (tree / '.bobbin').mkdir()
    (tree / '.bobbin' / 'metrics.jsonl').write_text('{}\n')
    (tree / '.work').mkdir()
    (tree / '.work' / 'publication-receipt.json').write_text('{}')
    if record:
        eph.write(root, {'name': tree.name, 'state': eph.DONE,
                         'kit_mcp_sha256': hashlib.sha256(b'{"mcpServers": {}}').hexdigest(),
                         'kit_settings_sha256': hashlib.sha256(b'{"settings": 1}').hexdigest()})
    assert git(tree, 'status', '--porcelain') == ''  # all of it is ignored


def test_an_orphan_tree_whose_only_ignored_paths_are_the_kit_is_reaped(project, tmp_path):
    root, primary, tree = project
    _ignored_kit(root, primary, tree, tmp_path)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith(': removed') and not tree.exists()


@pytest.mark.parametrize('case', ['unknown-file', 'changed-projection', 'changed-settings',
                                  'receipt-link-mismatch', 'no-record'])
def test_ignored_paths_that_are_not_proven_kit_keep_the_tree(project, tmp_path, case):
    root, primary, tree = project
    _ignored_kit(root, primary, tree, tmp_path, record=case != 'no-record')
    if case == 'unknown-file':
        (tree / 'unknown-output').mkdir()
        (tree / 'unknown-output' / 'result.bin').write_text('agent output')
    if case == 'changed-projection':
        from shantytown.kit_projection import fingerprint, RECEIPT
        (tree / '.agents' / 'hooks.json').write_text('{}')
        (tree / RECEIPT).write_text(json.dumps(
            {'version': 1, 'files': {'.agents/hooks.json': fingerprint(tree, '.agents/hooks.json')}}))
        (tree / '.agents' / 'hooks.json').write_text('{"changed": true}')
    if case == 'changed-settings':
        (tree / '.claude' / 'settings.local.json').write_text('{"settings": 2}')
    if case == 'receipt-link-mismatch':
        (tree / '.claude' / 'skills' / 'bobbin').unlink()
        (tree / '.claude' / 'skills' / 'bobbin').symlink_to(tmp_path)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    reason = {'changed-projection': 'projected kit changed'}.get(
        case, 'ignored output is not known build debris')
    assert result[0].endswith(f'kept ({reason})') and tree.exists()


def _admits_within(root, seconds=2.0):
    """Whether a spawn's admission (the ephemeral ledger lock) gets in within `seconds`."""
    import threading
    got = threading.Event()

    def admit():
        with eph.lock(root):
            got.set()
    thread = threading.Thread(target=admit, daemon=True)
    thread.start()
    return got.wait(seconds)


@pytest.mark.parametrize('orphan', [True, False])
def test_a_spawn_admits_within_2s_while_a_reap_is_mid_tree(project, monkeypatch, orphan):
    root, _, tree = project
    if not orphan:
        eph.write(root, {'name': tree.name, 'state': eph.DONE})
    probes = []
    real_inspect, real_git = ew.inspect_tree, event_cleanup.git

    def inspect(*args, **kwargs):
        probes.append(('inspect', _admits_within(root)))
        return real_inspect(*args, **kwargs)

    def git(*args):
        if 'remove' in args:
            mark = (eph.read(root, tree.name) or {}).get('worktree_reaping')
            probes.append(('remove', _admits_within(root)))
            probes.append(('marked', orphan or (mark or {}).get('pid') == os.getpid()))
        return real_git(*args)
    monkeypatch.setattr(ew, 'inspect_tree', inspect)
    monkeypatch.setattr(event_cleanup, 'git', git)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith(': removed') and not tree.exists()
    assert {name for name, _ in probes} == {'inspect', 'remove', 'marked'}
    assert all(ok for _, ok in probes), probes
    if not orphan:
        rec = eph.read(root, tree.name)
        assert 'worktree_reaping' not in rec
        assert rec['worktree_teardowns'][-1]['result'] == 'removed orphan'


def test_a_live_reaping_mark_or_a_state_change_keeps_the_tree(project, monkeypatch):
    root, _, tree = project
    eph.write(root, {'name': tree.name, 'state': eph.DONE,
                     'worktree_reaping': {'pid': 1, 'at': 0}})  # pid 1 is always alive
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith('kept (reap in progress by pid 1)') and tree.exists()
    eph.write(root, {'name': tree.name, 'state': eph.DONE})
    real = ew.inspect_tree

    def respawned(*args, **kwargs):  # decided outside the lock, then the job came back
        eph.write(root, {'name': tree.name, 'state': eph.LIVE})
        return real(*args, **kwargs)
    monkeypatch.setattr(ew, 'inspect_tree', respawned)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith('kept (job state changed)') and tree.exists()
    assert 'worktree_reaping' not in eph.read(root, tree.name)


def test_a_dead_reapers_mark_does_not_hold_the_tree(project):
    root, _, tree = project
    eph.write(root, {'name': tree.name, 'state': eph.DONE,
                     'worktree_reaping': {'pid': 2 ** 22 + 12345, 'at': 0}})
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith(': removed') and not tree.exists()
    assert 'worktree_reaping' not in eph.read(root, tree.name)
