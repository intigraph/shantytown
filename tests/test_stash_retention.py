"""Real Git preservation and refusal controls for stash-aware job reclamation."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from shantytown import discard, ephemeral as eph, ephemeral_worktrees as ew, event_cleanup
from shantytown import stash_retention as sr
from shantytown.tooling import BEGIN, END


def git(tree, *args, check=True):
    return subprocess.run(['git', '-C', str(tree), '-c', 'user.name=Fixture',
                           '-c', 'user.email=fixture@example.invalid', *args],
                          check=check, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def recordless(tmp_path, monkeypatch, request):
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
    tree = tmp_path / 'project-wt' / getattr(request, 'param', 'eph-task-abcdef')
    git(primary, 'worktree', 'add', '-qb', 'wt/' + tree.name, str(tree))
    root = tmp_path / 'state'
    root.mkdir()
    monkeypatch.setattr(ew, 'inventory', lambda: iter([tree]))
    monkeypatch.setattr(event_cleanup, 'in_use', lambda _: False)
    return root, primary, tree


@pytest.fixture
def project(recordless):
    root, _, tree = recordless
    eph.write(root, {'name': tree.name, 'state': eph.DONE})
    return recordless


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
def test_live_or_bound_ledger_is_not_released(project, state, bound):
    root, _, tree = project
    stash(tree)
    record = dict(name=tree.name, state=state)
    if bound:
        record['uid_binding'] = {'uid': 12345}
    eph.write(root, record)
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


def test_orphan_budget_rotates_without_trusting_stored_paths(tmp_path, monkeypatch):
    trees = [tmp_path / f'eph-task-{i:06d}' for i in range(3)]
    monkeypatch.setattr(ew, 'inventory', lambda: iter(trees))
    monkeypatch.setattr(ew, 'ORPHAN_BATCH', 1)
    seen = []
    for tree in trees:
        tree.mkdir()
    for step in range(4):
        result = ew.reap_worktrees(tmp_path, now=step * eph.SWEEP_INTERVAL_S,
                                   pane_alive=lambda name: seen.append(name) or True)
        assert 'deferred' in result[-1]
    assert seen == ['st-' + p.name for p in trees + trees[:1]]
    seen.clear()
    ew.reap_worktrees(tmp_path, dry_run=True, now=3 * eph.SWEEP_INTERVAL_S,
                      pane_alive=lambda name: seen.append(name) or True)
    assert sorted(seen) == ['st-' + p.name for p in trees]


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
                                  'receipt-link-mismatch'])
def test_ignored_paths_that_are_not_proven_kit_keep_the_tree(project, tmp_path, case):
    root, primary, tree = project
    _ignored_kit(root, primary, tree, tmp_path)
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
    reason = ('projected kit changed' if case == 'changed-projection'
              else 'ignored output is not known build debris')
    assert result[0].endswith(f'kept ({reason})') and tree.exists()


def test_a_pytest_cache_listed_file_by_file_does_not_keep_an_ended_tree(project):
    # pytest writes .pytest_cache/.gitignore containing '*', so git lists the
    # cache's files one by one and none of their names is a cache name.
    root, primary, tree = project
    (tree / '.pytest_cache' / 'v' / 'cache').mkdir(parents=True)
    (tree / '.pytest_cache' / '.gitignore').write_text('# Created by pytest automatically.\n*\n')
    (tree / '.pytest_cache' / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
    (tree / '.pytest_cache' / 'README.md').write_text('# pytest cache directory #\n')
    (tree / '.pytest_cache' / 'v' / 'cache' / 'nodeids').write_text('[]')
    listed = git(tree, 'ls-files', '--others', '--ignored', '--exclude-standard', '--directory')
    assert '.pytest_cache/README.md' in listed.splitlines()
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith(': removed') and not tree.exists()


def test_agent_output_beside_a_self_ignored_cache_still_keeps_the_tree(project):
    root, primary, tree = project
    with (primary / '.git' / 'info' / 'exclude').open('a') as exclude:
        exclude.write('.playwright-mcp/\n')
    (tree / '.pytest_cache').mkdir()
    (tree / '.pytest_cache' / '.gitignore').write_text('*\n')
    (tree / '.pytest_cache' / 'README.md').write_text('cache\n')
    (tree / '.playwright-mcp').mkdir()
    (tree / '.playwright-mcp' / 'shoot-before.js').write_text('// agent output\n')
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith('kept (ignored output is not known build debris)') and tree.exists()


@pytest.mark.parametrize('rel, folders, known', [
    ('.pytest_cache/README.md', ['.pytest_cache'], True),
    ('.pytest_cache/v/cache/nodeids', ['.pytest_cache', '.pytest_cache/v'], True),
    ('pkg/__pycache__/m.cpython-311.pyc', ['pkg/__pycache__'], True),
    ('.playwright-mcp/shoot.js', ['.playwright-mcp'], False),
    ('.pytest_cache/README.md', [], False),           # the folder itself was not listed
    ('notes/pytest_cache.md', ['notes'], False)])
def test_under_derived_judges_by_a_listed_known_cache_folder_only(tmp_path, rel, folders, known):
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text('x')
    assert ew.under_derived(tmp_path, rel, folders) is known


def test_a_symlinked_cache_name_does_not_release_what_lies_under_it(tmp_path):
    (tmp_path / 'elsewhere').mkdir()
    (tmp_path / 'elsewhere' / 'work.txt').write_text('agent output')
    (tmp_path / 'build').symlink_to(tmp_path / 'elsewhere', target_is_directory=True)
    assert ew.under_derived(tmp_path, 'build/work.txt', ['build']) is False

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
def test_a_spawn_admits_within_2s_while_a_reap_is_mid_tree(recordless, monkeypatch, orphan):
    root, primary, tree = recordless
    if orphan:
        settings_only(root, primary, tree)
    else:
        eph.write(root, {'name': tree.name, 'state': eph.DONE})
    probes = []
    real_inspect, real_aside = ew.inspect_tree, discard.aside

    def inspect(*args, **kwargs):
        probes.append(('inspect', _admits_within(root)))
        return real_inspect(*args, **kwargs)

    def aside(*args, **kwargs):
        mark = (eph.read(root, tree.name) or {}).get('worktree_reaping')
        probes.append(('remove', _admits_within(root)))
        probes.append(('marked', orphan or (mark or {}).get('pid') == os.getpid()))
        return real_aside(*args, **kwargs)
    monkeypatch.setattr(ew, 'inspect_tree', inspect)
    monkeypatch.setattr(discard, 'aside', aside)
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
    # interval_s=0: the first pass recorded an attempt; retry now, not next interval.
    result = ew.reap_worktrees(root, pane_alive=lambda _: False, interval_s=0)
    assert result[0].endswith('kept (job state changed)') and tree.exists()
    assert 'worktree_reaping' not in eph.read(root, tree.name)


def test_a_dead_reapers_mark_does_not_hold_the_tree(project):
    root, _, tree = project
    eph.write(root, {'name': tree.name, 'state': eph.DONE,
                     'worktree_reaping': {'pid': 2 ** 22 + 12345, 'at': 0}})
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith(': removed') and not tree.exists()
    assert 'worktree_reaping' not in eph.read(root, tree.name)


def _kept_tree(tmp_path, primary, name):
    tree = tmp_path / 'project-wt' / name
    git(primary, 'worktree', 'add', '-qb', 'wt/' + name, str(tree))
    (tree / 'source.txt').write_text('uncommitted work keeps this tree\n')
    return tree


def test_a_kept_tree_is_retried_once_per_interval_least_recent_first(project, monkeypatch, tmp_path):
    """~1000 ended trees, every one re-proved on every 15-minute
    tend pass, was 300 s of a 324 s pass. A kept tree waits out the interval;
    the deferral is counted and never removes anything."""
    root, primary, tree = project
    (tree / 'source.txt').write_text('uncommitted work keeps this tree\n')
    second = _kept_tree(tmp_path, primary, 'eph-task-bcdef0')
    monkeypatch.setattr(ew, 'inventory', lambda: iter([tree, second]))
    guarded = []
    real_guard = __import__('shantytown.workspace_preservation', fromlist=['guard']).guard

    def counting_guard(root_, owner, t, **kw):
        guarded.append(t.name)
        return real_guard(root_, owner, t, **kw)
    monkeypatch.setattr('shantytown.workspace_preservation.guard', counting_guard)
    first = ew.reap_worktrees(root, pane_alive=lambda _: False, now=1000.0)
    assert sorted(guarded) == sorted([tree.name, second.name])
    assert all('kept' in line for line in first)
    guarded.clear()
    soon = ew.reap_worktrees(root, pane_alive=lambda _: False, now=1000.0 + 60)
    assert guarded == []
    assert soon[-1].startswith('job worktrees: 2 kept tree(s) deferred')
    assert tree.exists() and second.exists()
    later = ew.reap_worktrees(root, pane_alive=lambda _: False,
                              now=1000.0 + eph.SWEEP_INTERVAL_S)
    assert sorted(guarded) == sorted([tree.name, second.name])
    assert not any('deferred' in line for line in later)


def test_the_pass_budget_stops_new_trees_and_rotates_the_rest_first(project, monkeypatch, tmp_path):
    root, primary, tree = project
    (tree / 'source.txt').write_text('uncommitted work keeps this tree\n')
    second = _kept_tree(tmp_path, primary, 'eph-task-bcdef0')
    monkeypatch.setattr(ew, 'inventory', lambda: iter([tree, second]))
    ticks = iter([0.0, 0.0, 99.0, 99.0, 99.0])     # the budget is spent after one tree
    out = ew.reap_worktrees(root, pane_alive=lambda _: False, now=1000.0,
                            clock=lambda: next(ticks), budget_s=10)
    assert out[-1].startswith('job worktrees: 1 kept tree(s) deferred')
    state = json.loads((root / 'cleanup' / ew.SWEEP_STATE).read_text())
    assert list(state) == [str(tree)]
    # Next pass: the never-tried tree goes first, even within the same budget.
    ticks = iter([0.0, 0.0, 99.0, 99.0, 99.0])
    ew.reap_worktrees(root, pane_alive=lambda _: False, now=1000.0 + eph.SWEEP_INTERVAL_S,
                      clock=lambda: next(ticks), budget_s=10)
    state = json.loads((root / 'cleanup' / ew.SWEEP_STATE).read_text())
    assert state[str(second)] == 1000.0 + eph.SWEEP_INTERVAL_S
    assert state[str(tree)] == 1000.0


def test_a_dry_run_records_no_attempt_and_live_jobs_are_never_deferred(project, monkeypatch):
    root, primary, tree = project
    (tree / 'source.txt').write_text('uncommitted work keeps this tree\n')
    ew.reap_worktrees(root, pane_alive=lambda _: False, now=1000.0, dry_run=True)
    assert not (root / 'cleanup' / ew.SWEEP_STATE).exists()
    eph.write(root, dict(name=tree.name, state=eph.LIVE))
    for now in (1000.0, 1001.0):
        out = ew.reap_worktrees(root, pane_alive=lambda _: False, now=now)
        assert out == [f'{tree.name}: orphan worktree {tree}: kept (live or bound job)']


def test_unreadable_sweep_state_retries_every_tree(project):
    root, primary, tree = project
    (tree / 'source.txt').write_text('uncommitted work keeps this tree\n')
    (root / 'cleanup').mkdir(exist_ok=True)
    (root / 'cleanup' / ew.SWEEP_STATE).write_text('{not json')
    out = ew.reap_worktrees(root, pane_alive=lambda _: False, now=1000.0)
    assert 'deferred' not in out[-1] and 'kept' in out[0]


def test_the_budget_starts_after_the_ledger_lock_is_acquired(project, monkeypatch):
    """Measured: a pass that waited 124 s on another holder's ledger lock
    deferred every tree, because its budget had run out before it began."""
    root, primary, tree = project
    (tree / 'source.txt').write_text('uncommitted work keeps this tree\n')
    now = [0.0]
    real_lock = eph.lock
    from contextlib import contextmanager

    @contextmanager
    def slow_lock(r):
        now[0] += 500.0                      # another holder, for 500 s
        with real_lock(r):
            yield
    monkeypatch.setattr(eph, 'lock', slow_lock)
    out = ew.reap_worktrees(root, pane_alive=lambda _: False, now=1000.0,
                            clock=lambda: now[0], budget_s=60)
    assert not any('deferred' in line for line in out)
    assert 'kept' in out[0]


@pytest.mark.parametrize('case, reaped', [('pytest-cache', True), ('mdbook', True),
                                          ('book-without-toml', False), ('book-toml-symlink', False)])
def test_pytest_cache_and_mdbook_output_are_build_debris_only_by_proof(project, case, reaped):
    root, primary, tree = project
    with (primary / '.git' / 'info' / 'exclude').open('a') as exclude:
        exclude.write('.pytest_cache/\n/docs/book/book/\n')
    if case == 'pytest-cache':
        (tree / '.pytest_cache' / 'v' / 'cache').mkdir(parents=True)
        (tree / '.pytest_cache' / 'v' / 'cache' / 'nodeids').write_text('[]')
    else:
        (tree / 'docs' / 'book' / 'book').mkdir(parents=True)
        (tree / 'docs' / 'book' / 'book' / 'index.html').write_text('<html></html>')
        if case == 'mdbook':
            (tree / 'docs' / 'book' / 'book.toml').write_text('[book]\n')
        if case == 'book-toml-symlink':
            (tree / 'docs' / 'book.toml').write_text('[book]\n')
            (tree / 'docs' / 'book' / 'book.toml').symlink_to('../book.toml')
        # Tracked book sources, so git names the ignored `book/` dir itself
        # rather than collapsing an all-ignored `docs/` into one entry.
        (tree / 'docs' / 'book' / 'src').mkdir()
        (tree / 'docs' / 'book' / 'src' / 'SUMMARY.md').write_text('# Summary\n')
        git(tree, 'add', 'docs')
        git(tree, 'commit', '-qm', 'book sources')
        git(tree, 'push', '-q', 'origin', 'HEAD:refs/heads/topic')
    assert git(tree, 'status', '--porcelain') == ''
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    if reaped:
        assert result[0].endswith(': removed') and not tree.exists()
    else:
        assert result[0].endswith('kept (ignored output is not known build debris)') and tree.exists()


@pytest.mark.parametrize('case,reaped', [
    ('installed', True), ('no-project-file', False), ('no-pkg-info', False),
    ('extra-file', False), ('nested-directory', False), ('symlink-inside', False),
    ('beside-unpushed-commit', False)])
def test_install_metadata_releases_an_ended_tree_only_by_proof(project, tmp_path, case, reaped):
    root, primary, tree = project
    with (primary / '.git' / 'info' / 'exclude').open('a') as exclude:
        exclude.write('*.egg-info/\n')
    if case != 'no-project-file':
        (tree / 'pyproject.toml').write_text('[project]\nname = "fixture"\n')
        git(tree, 'add', 'pyproject.toml')
        git(tree, 'commit', '-qm', 'project file')
        if case != 'beside-unpushed-commit':
            git(tree, 'push', '-q', 'origin', 'HEAD:refs/heads/topic')
    egg = tree / 'fixture.egg-info'
    egg.mkdir()
    for name in ('PKG-INFO', 'SOURCES.txt', 'dependency_links.txt', 'entry_points.txt',
                 'requires.txt', 'top_level.txt'):
        (egg / name).write_text('generated\n')
    if case == 'no-pkg-info':
        (egg / 'PKG-INFO').unlink()
    if case == 'extra-file':
        (egg / 'notes.md').write_text('agent output')
    if case == 'nested-directory':
        (egg / 'work').mkdir()
        (egg / 'work' / 'notes.md').write_text('agent output')
    if case == 'symlink-inside':
        (egg / 'requires.txt').unlink()
        (egg / 'requires.txt').symlink_to(tmp_path)
    assert git(tree, 'status', '--porcelain') == ''
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    if reaped:
        assert result[0].endswith(': removed') and not tree.exists()
    else:
        assert ': kept (' in result[0] and tree.exists() and egg.exists()
        if case != 'beside-unpushed-commit':
            assert result[0].endswith('kept (ignored output is not known build debris)')


def test_install_metadata_is_not_a_cache_that_a_kept_tree_loses(tmp_path):
    # An editable install in a tree that stays still reads this directory.
    (tmp_path / 'pyproject.toml').write_text('[project]\n')
    egg = tmp_path / 'fixture.egg-info'
    egg.mkdir()
    (egg / 'PKG-INFO').write_text('generated\n')
    assert ew.install_metadata(egg) and not event_cleanup.derived(egg)


def test_derived_names_a_book_dir_only_beside_book_toml(tmp_path):
    (tmp_path / 'book').mkdir()
    assert not event_cleanup.derived(tmp_path / 'book')
    (tmp_path / 'book.toml').write_text('[book]\n')
    assert event_cleanup.derived(tmp_path / 'book')
    assert event_cleanup.derived(tmp_path / '.pytest_cache')
    assert not event_cleanup.derived(tmp_path / 'books')


def test_one_stash_read_per_inspection_and_fresh_proof_after_claim(project, monkeypatch):
    root, _, tree = project
    reads = []
    original = sr.kit_stashes

    def observe(*args, **kwargs):
        reads.append(tree.exists())
        return original(*args, **kwargs)

    monkeypatch.setattr(sr, 'kit_stashes', observe)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith(': removed')
    assert reads == [True, True]


def test_new_stash_between_inspection_and_claim_keeps_tree(project, monkeypatch):
    root, _, tree = project
    claim = ew._claim

    def changed(*args, **kwargs):
        stash(tree)
        return claim(*args, **kwargs)

    monkeypatch.setattr(ew, '_claim', changed)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert 'kept (worktree changed or in use)' in result[0]
    assert tree.exists()
    assert git(tree, 'stash', 'list')


@pytest.mark.parametrize('use, reason', [(True, 'worktree in use'),
                                         (None, 'worktree process state unknown')])
def test_a_kept_tree_says_whether_it_was_in_use_or_unknown(project, monkeypatch, use, reason):
    # The two answers were joined in one reason, so a reader could not tell a
    # process holding the tree from a probe that could not see.
    root, primary, tree = project
    monkeypatch.setattr(event_cleanup, 'in_use', lambda _: use)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    assert result[0].endswith(f'kept ({reason})') and tree.exists()


def _ended(root, tree, text):
    eph.write(root, {'name': tree.name, 'state': eph.DONE, 'workspace': str(tree),
                     'workspace_teardown': text})


def test_the_list_shows_the_sweeps_latest_reason_for_a_kept_tree(project):
    # The end-of-job text said "process state unknown"; the sweep later kept
    # the tree for its agent output, and the list never said so.
    root, primary, tree = project
    _ended(root, tree, 'kept (worktree process state unknown)')
    with (primary / '.git' / 'info' / 'exclude').open('a') as exclude:
        exclude.write('.playwright-mcp/\n')
    (tree / '.playwright-mcp').mkdir()
    (tree / '.playwright-mcp' / 'shoot-before.js').write_text('// agent output\n')
    ew.reap_worktrees(root, pane_alive=lambda _: False)
    rec = eph.read(root, tree.name)
    assert eph.latest_teardown(rec) == (
        'kept (ignored output is not known build debris) (later sweep)')
    first = rec['worktree_sweep']['at']
    ew.reap_worktrees(root, pane_alive=lambda _: False, interval_s=0)
    assert eph.read(root, tree.name)['worktree_sweep']['at'] == first  # unchanged: not rewritten
    (tree / '.playwright-mcp' / 'shoot-before.js').unlink()
    (tree / '.playwright-mcp').rmdir()
    ew.reap_worktrees(root, pane_alive=lambda _: False, interval_s=0)
    assert not tree.exists()
    assert eph.latest_teardown(eph.read(root, tree.name)) == 'removed orphan (later sweep)'


def test_recordless_mixed_kit_is_listed_only_after_regular_sweep(recordless, tmp_path):
    root, primary, tree = recordless
    _ignored_kit(root, primary, tree, tmp_path, record=False)
    (eph.ledger_dir(root) / tree.name).mkdir(parents=True)
    os.utime(tree, (1, 1))
    ew.reap_worktrees(root, pane_alive=lambda _: False, dry_run=True)
    assert not (root / 'cleanup' / ew.DECISIONS).exists()
    ew.reap_worktrees(root, pane_alive=lambda _: False)
    line, = ew.render_operator_decisions(root)
    assert str(tree) in line and 'unexpected worktree status' in line and tree.exists()


def settings_only(root, primary, tree):
    (eph.ledger_dir(root) / tree.name).mkdir(parents=True)
    with (primary / '.git/info/exclude').open('a') as exclude:
        exclude.write('.claude/\n')
    settings = tree / '.claude/settings.local.json'
    settings.parent.mkdir()
    settings.write_text('{"permissions":{"allow":["Read(./**)"],"deny":[]}}')
    os.utime(tree, (1, 1))
    return settings


@pytest.mark.parametrize('recordless', ['eph-review-abcdef'], indirect=True)
@pytest.mark.parametrize('case, reason', [
    ('eligible', None),
    ('extra', 'unexpected worktree status'),
    ('changed', 'settings changed'),
    ('nested', 'settings changed'),
    ('unpublished', 'unpushed'),
    ('unknown', 'process state unknown'),
    ('young', 'too young'),
    ('missing', 'job directory'),
    ('link', 'job directory'),
    ('race', 'settings changed'),
    ('late-edit', 'settings changed'),
    ('last-file', 'unexpected worktree status'),
    ('last-edit', 'settings changed'),
    ('duplicate', 'settings changed'),
    ('active', 'worktree in use'),
    ('submodule', 'submodules present'),
    ('submodule-store', 'submodules present'),
])
def test_recordless_sweep(recordless, monkeypatch, case, reason):
    root, primary, tree = recordless
    settings = settings_only(root, primary, tree)
    if case == 'extra':
        (settings.parent / 'private').write_text('notes')
    if case == 'changed':
        settings.write_text('{"permissions": {}, "hooks": {}}')
    if case == 'nested':
        settings.write_text('{"permissions": {"notes": "private"}}')
    if case == 'unpublished':
        git(tree, 'commit', '--allow-empty', '-qm', 'private')
    if case == 'unknown':
        monkeypatch.setattr(event_cleanup, 'in_use', lambda _: None)
    if case == 'young':
        os.utime(tree)
    if case in ('missing', 'link'):
        folder = eph.ledger_dir(root) / tree.name
        folder.rmdir()
        if case == 'link':
            folder.symlink_to(primary)
    if case == 'active':
        monkeypatch.setattr(event_cleanup, 'in_use', lambda _: True)
    if case == 'submodule':
        (tree / 'sub').mkdir()
        git(tree, 'update-index', '--add', '--cacheinfo', '160000,' + 'a' * 40 + ',sub')
        git(tree, 'commit', '-qm', 'add a submodule')
        git(tree, 'push', '-q', 'origin', 'HEAD:main')
        os.utime(tree, (1, 1))
    if case == 'submodule-store':
        (Path(git(tree, 'rev-parse', '--absolute-git-dir')) / 'modules').mkdir()
    if case == 'duplicate':
        settings.write_text('{"permissions": "notes", "permissions":{"allow": [], "deny": []}}')
    if case == 'late-edit':
        from shantytown import workspace_preservation
        guard = workspace_preservation.guard
        calls = []

        def edit(*args, **kwargs):
            result = guard(*args, **kwargs)
            calls.append(result)
            if len(calls) == 2:
                settings.write_text('{"permissions":{"allow":["private"],"deny":[]}}')
            return result

        monkeypatch.setattr(workspace_preservation, 'guard', edit)
    if case in ('race', 'last-file', 'last-edit'):
        claim = ew._claim
        claims = 0

        def change(*args):
            nonlocal claims
            claim(*args)
            claims += 1
            if case == 'race':
                settings.write_text('{"private": true}')
            elif claims == 2:
                if case == 'last-file':
                    (settings.parent / 'private').write_text('notes')
                else:
                    settings.write_text('{"permissions":{"allow":["private"],"deny":[]}}')

        monkeypatch.setattr(ew, '_claim', change)
    result = ew.reap_worktrees(root, pane_alive=lambda _: False)
    lines = ew.render_operator_decisions(root)
    if reason:
        assert tree.exists() and reason in result[0], result
        assert len(lines) == 1 and reason in lines[0], lines
        if case == 'last-file':
            assert (settings.parent / 'private').read_text() == 'notes'
    else:
        assert not tree.exists() and result[0].endswith(': removed'), result
        assert not lines
    assert git(primary, 'rev-parse', 'wt/' + tree.name)


@pytest.mark.parametrize('recordless', ['eph-review-abcdef'], indirect=True)
@pytest.mark.parametrize('retry', [False, True])
def test_review_teardown_retains_record_with_tree(recordless, retry):
    from shantytown import ephemeral_archive as archive
    root, primary, tree = recordless
    rec = dict(name=tree.name, job='review', item='it-1', workspace=str(tree),
               repo='example/project', pr=7, harness='claude', worktree_of=str(primary),
               state=eph.LAUNCHING if retry else eph.LIVE)
    ticket = None
    if retry:
        ticket = eph.ticket_for(eph.Request(job='review', item='it-1'), harness='claude',
                                priority=1, requester='boss', now=1)
        rec['ticket'] = ticket['id']
    else:
        rec['result'] = dict(verdict='approve', cause='report', summary='ok', at=1)
    eph.write_attended_settings(rec, unattended=False)
    eph.write(root, rec)
    (tree / 'source.txt').write_text('keep this work')
    eph.teardown(root, tree.name, kill_session=lambda _: None, session_exists=lambda _: False,
                 requeue=ticket, now=2)
    assert eph.tickets(root) == ([ticket] if retry else [])
    ended = eph.read(root, tree.name)
    assert tree.exists() and ended and ended['state'] == eph.DONE
    assert ended['kit_settings_sha256'] == rec['kit_settings_sha256']
    if retry:
        assert eph.claim_record(ticket, [ended]) is None
        later = archive.ARCHIVE_AFTER_S + 10
        assert archive.keep_reason(root, ended, later) == 'tree still on disk'
        assert archive.keep_reason(root, dict(ended, workspace=None), later) is None
    else:
        assert ended['result'] == rec['result']
