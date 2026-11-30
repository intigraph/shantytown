import json
import os
from pathlib import Path
import subprocess

import pytest

from shantytown import event_cleanup as c


def git(*args):
    p = subprocess.run(['git', *map(str, args)], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    remote = tmp_path / 'remote.git'
    git('init', '--bare', remote)
    primary = tmp_path / 'primary'
    git('clone', remote, primary)
    git('-C', primary, 'config', 'user.name', 'Fixture')
    git('-C', primary, 'config', 'user.email', 'fixture@example.invalid')
    (primary / '.gitignore').write_text('build/\nnode_modules/\ntarget/\n')
    (primary / 'source').write_text('work\n')
    git('-C', primary, 'add', '.')
    git('-C', primary, 'commit', '-m', 'fixture')
    git('-C', primary, 'push', 'origin', 'HEAD')
    tree = tmp_path / 'worker'
    git('-C', primary, 'worktree', 'add', '-b', 'worker', tree)
    return tmp_path / 'state', primary, tree


def sweep(repo, **kw):
    root, primary, tree = repo
    return c.cleanup(root, 'worker', [tree], primary=[primary], trigger='ephemeral',
                     busy=lambda p: False, log=lambda s: None, **kw)


def test_clean_remote_backed_tree_removed_without_deleting_branch(repo):
    root, primary, tree = repo
    (tree / 'build').mkdir()
    (tree / 'build/output').write_bytes(b'x' * 8192)
    rows = sweep(repo)
    assert not tree.exists()
    assert sum(row['bytes'] for row in rows) > 8192
    assert git('-C', primary, 'rev-parse', 'worker')
    assert 'trigger="ephemeral"' in c.metrics(root)


@pytest.mark.parametrize('case', ['dirty', 'untracked', 'unpushed', 'stash', 'locked'])
def test_work_is_retained(repo, case):
    _, primary, tree = repo
    if case == 'dirty':
        (tree / 'source').write_text('valuable\n')
    elif case == 'untracked':
        (tree / 'new-work').write_text('valuable\n')
    elif case == 'unpushed':
        (tree / 'source').write_text('valuable\n')
        git('-C', tree, 'commit', '-am', 'local-only')
    elif case == 'stash':
        (tree / 'source').write_text('valuable\n')
        git('-C', tree, 'stash', 'push')
    else:
        git('-C', primary, 'worktree', 'lock', tree)
    sweep(repo)
    assert tree.is_dir()
    if case == 'stash':
        assert git('-C', tree, 'stash', 'list')


def test_dirty_tree_loses_only_ignored_derived_output(repo):
    _, _, tree = repo
    (tree / 'source').write_text('valuable\n')
    (tree / 'build').mkdir()
    (tree / 'build/output').write_text('derived')
    sweep(repo)
    assert (tree / 'source').read_text() == 'valuable\n'
    assert not (tree / 'build').exists()


def test_primary_is_retained(repo):
    root, primary, _ = repo
    c.cleanup(root, 'worker', [primary], primary=[primary], trigger='cycle',
              busy=lambda p: False, log=lambda s: None)
    assert primary.exists()


def test_in_use_and_unknown_are_retained(repo):
    root, _, tree = repo
    output = tree / 'build'
    output.mkdir()
    (output / 'output').write_text('derived')
    for result in (True, None):
        c.cleanup(root, 'worker', [tree], trigger='ephemeral', busy=lambda p: result,
                  log=lambda s: None)
        assert output.is_dir() and tree.is_dir()


def test_link_escape_never_removed(repo):
    _, _, tree = repo
    outside = tree.parent / 'precious'
    outside.mkdir()
    (outside / 'data').write_text('preserve')
    (tree / 'build').symlink_to(outside, target_is_directory=True)
    sweep(repo)
    assert (outside / 'data').read_text() == 'preserve'
    assert tree.exists()


def test_external_targets_require_owner_and_keep_newest(repo):
    root, primary, tree = repo
    root.mkdir()
    older, newer, foreign = [tree.parent / n for n in ('old-target', 'new-target', 'foreign')]
    for p in (older, newer, foreign):
        p.mkdir()
        (p / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55')
        (p / 'output').write_bytes(b'x' * 4096)
    os.utime(older, (1, 1))
    data = {'version': 1, 'owners': {'worker': {'targets': [
        {'path': str(p), 'repo': str(primary)} for p in (older, newer)]}}}
    (root / 'cleanup.json').write_text(json.dumps(data))
    sweep(repo)
    assert not older.exists()
    assert newer.is_dir() and foreign.is_dir()


def test_process_fd_positive_and_unreadable_proc(tmp_path):
    proc = tmp_path / 'proc'
    fd = proc / '123/fd'
    fd.mkdir(parents=True)
    target = tmp_path / 'target'
    target.mkdir()
    (proc / '123/cwd').symlink_to(tmp_path)
    (fd / '4').symlink_to(target / 'artifact')
    assert c.in_use(target, proc) is True
    assert c.in_use(target, tmp_path / 'missing') is None


def test_failed_fetch_preserves_worktree(repo):
    from types import SimpleNamespace
    _, _, tree = repo
    def failed_fetch(*args):
        if 'fetch' in args:
            return SimpleNamespace(returncode=1, stdout='', stderr='offline')
        return c.git(*args)
    sweep(repo, run=failed_fetch)
    assert tree.is_dir()


def test_dirty_change_during_fetch_preserved(repo):
    _, _, tree = repo
    def changed_fetch(*args):
        result = c.git(*args)
        if 'fetch' in args:
            (tree / 'source').write_text('new work during fetch')
        return result
    sweep(repo, run=changed_fetch)
    assert (tree / 'source').read_text() == 'new work during fetch'


def test_corrupt_counter_does_not_break_metrics(tmp_path):
    (tmp_path / 'cleanup').mkdir()
    (tmp_path / 'cleanup/bytes.json').write_text('bad')
    assert 'unknown' in c.metrics(tmp_path)
    assert ' 0\n' not in c.metrics(tmp_path)


def test_ignored_target_kept_warm_and_receipt_persisted(repo):
    root, _, tree = repo
    (tree / 'target').mkdir()
    (tree / 'target/artifact').write_text('warm')
    sweep(repo)
    assert (tree / 'target/artifact').read_text() == 'warm'
    rows = [json.loads(line) for line in (root / 'cleanup/events.jsonl').read_text().splitlines()]
    assert any(row['reason'] == 'kept warm' for row in rows)
    assert all(row['owner'] == 'worker' and row['trigger'] == 'ephemeral' for row in rows)


def test_locked_tree_preserves_even_ignored_build_output(repo):
    _, primary, tree = repo
    (tree / 'build').mkdir()
    (tree / 'build/output').write_text('retained by lock')
    git('-C', primary, 'worktree', 'lock', tree)
    sweep(repo)
    assert (tree / 'build/output').read_text() == 'retained by lock'


def test_receipt_matches_allocated_du_for_removed_output(repo):
    _, _, tree = repo
    (tree / 'source').write_text('retain source')
    output = tree / 'build'
    output.mkdir()
    (output / 'blob').write_bytes(b'x' * 19001)
    measured = int(subprocess.check_output(['du', '-s', '-B1', str(output)], text=True).split()[0])
    rows = sweep(repo)
    assert next(row['bytes'] for row in rows if row['path'] == str(output)) == measured
    assert not output.exists() and tree.exists()


def test_stale_remote_ref_without_peer_is_not_remote_proof(repo):
    _, _, tree = repo
    git('-C', tree, 'remote', 'remove', 'origin')
    git('-C', tree, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    sweep(repo)
    assert tree.exists()


def test_external_non_repository_declaration_cannot_remove_target(repo):
    root, _, tree = repo
    root.mkdir()
    plain = tree.parent / 'not-repository'
    plain.mkdir()
    targets = [tree.parent / name for name in ('older', 'newer')]
    for target in targets:
        target.mkdir()
        (target / 'CACHEDIR.TAG').write_text('cache')
    (root / 'cleanup.json').write_text(json.dumps({'version': 1, 'owners': {'worker': {
        'targets': [{'path': str(t), 'repo': str(plain)} for t in targets]}}}))
    sweep(repo)
    assert all(t.is_dir() for t in targets)
