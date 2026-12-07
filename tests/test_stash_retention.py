"""Real Git preservation and refusal controls for stash-aware job reclamation."""
import json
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
